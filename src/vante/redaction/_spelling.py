r"""The ways a secret can be written: as it is, percent-encoded, or escaped by `repr` or JSON.

`repr` and JSON escape with backslashes, and escaping twice, as in the `repr` of a `repr`,
escapes those backslashes again. So the number of backslashes before a character depends on
how often the text was escaped:

    escaped            never   once        twice
    backslash          \       \\          \\\\
    newline            (raw)   \n          \\n
    quote or slash     '       ' or \'     ' or \' or \\' or \\\'
"""

import re
from collections.abc import Collection
from typing import NamedTuple
from urllib.parse import quote

_BACKSLASH_REPEATS = (1, 2, 4)
"""How many backslashes one becomes when never, once or twice escaped."""

_CODE_BACKSLASHES = (1, 2)
r"""How many backslashes an escape such as ``\n`` or ``\u000a`` starts with."""

_QUOTES = "'\"/"
"""Characters escaped with only a backslash: quotes, which `repr` escapes only if it must, and
a slash, which some JSON encoders escape."""

_QUOTE_BACKSLASHES = (0, 1, 2, 3)
"""How many backslashes precede one of `_QUOTES`."""

_QUOTE_CODE_BACKSLASHES = (1, 2, 3)
"""How many start the hex escape of one of `_QUOTES`: three if `repr` escaped it first."""

_NAMED_ESCAPES = {"\n": "n", "\r": "r", "\t": "t", "\b": "b", "\f": "f"}

_BACKSLASH_RUNS = re.compile(r"(\\*)([^\\]?)")


class _Spelling(NamedTuple):
    """One way to write a character."""

    backslashes: Collection[int]
    """How many backslashes may come first."""
    pattern: str
    """What follows them."""
    length: int
    """How many UTF-8 bytes `pattern` can match at most."""


def spelled(value: str) -> str:
    """Match `value` with any of its characters escaped or percent-encoded."""
    return "".join(_unit(len(run), char) for run, char in _BACKSLASH_RUNS.findall(value))


def longest_spelling(value: str) -> int:
    """The most UTF-8 bytes `spelled(value)` can match."""
    return sum(
        max(_BACKSLASH_REPEATS)
        if char == "\\"
        else max(max(way.backslashes) + way.length for way in _spellings(char))
        for char in value
    )


def _unit(run: int, char: str) -> str:
    """Match `run` backslashes and the `char` after them, or the end of the value if empty.

    They are matched together because an escaped `char` starts with backslashes of its own.
    Each alternative fixes how many backslashes there are in all, so text matches in only one
    way. Matching them one by one would let a long run be divided in exponentially many ways.
    """
    alternatives: list[str] = []
    for way in _spellings(char):
        counts = {run * repeat + more for repeat in _BACKSLASH_REPEATS for more in way.backslashes}
        alternatives += _after_backslashes(counts, way.pattern)
    if run:
        # Some of the run percent-encoded; the plain run is covered above.
        encoded = _percent("\\")
        if run > 1:
            encoded = rf"(?!\\{{{run}}})(?:\\|{encoded}){{{run}}}"
        alternatives.append(encoded + _unit(0, char))
    return alternatives[0] if len(alternatives) == 1 else f"(?:{'|'.join(alternatives)})"


def _after_backslashes(counts: Collection[int], pattern: str) -> list[str]:
    """Match `pattern` after any of `counts` backslashes, most first.

    Each alternative starts with a literal, which lets `re` skip quickly to where a secret
    that starts with this could begin.
    """
    return [
        rf"\\\\{{{count - 1}}}{pattern}" if count > 1 else r"\\" * count + pattern
        for count in sorted(counts, reverse=True)
    ]


def _spellings(char: str) -> list[_Spelling]:
    """The ways to write `char`, which isn't a backslash and is empty at the end of a value.

    Covers `urllib.parse.quote` whatever its ``safe`` characters, `quote_plus`, which also
    turns a space into ``+``, `repr` of text and of UTF-8 bytes, and JSON. A character that
    `quote` never encodes has no other spelling: nothing else escapes it either.
    """
    size = len(char.encode())
    is_quote = char != "" and char in _QUOTES
    ways = [_Spelling(_QUOTE_BACKSLASHES if is_quote else (0,), re.escape(char), size)]
    if quote(char, safe="") == char:
        return ways
    ways.append(_Spelling((0,), _percent(char), 3 * size))
    if char == " ":
        ways.append(_Spelling((0,), r"\+", 1))
    if char in _NAMED_ESCAPES:
        ways.append(_Spelling(_CODE_BACKSLASHES, _NAMED_ESCAPES[char], 1))
    first = _QUOTE_CODE_BACKSLASHES if is_quote else _CODE_BACKSLASHES
    further = rf"\\{{{min(_CODE_BACKSLASHES)},{max(_CODE_BACKSLASHES)}}}"
    for codes in _codes(char):
        length = sum(map(len, codes)) + (len(codes) - 1) * max(_CODE_BACKSLASHES)
        ways.append(
            _Spelling(first, further.join(code[0] + _hex(code[1:]) for code in codes), length)
        )
    return ways


def _codes(char: str) -> list[list[str]]:
    r"""The hex escapes of `char`, each a list of codes without their backslashes: ``\xNN``
    for each UTF-8 byte or for the character, ``\uNNNN``, a surrogate pair of those, and
    ``\UNNNNNNNN``."""
    point = ord(char)
    codes: list[list[str]] = []
    if point > 0x7F:
        codes.append([f"x{byte:02X}" for byte in char.encode()])
    if point <= 0xFF:
        codes.append([f"x{point:02X}"])
    if point <= 0xFFFF:
        codes.append([f"u{point:04X}"])
    else:
        pair = char.encode("utf-16-be").hex().upper()
        codes += [[f"u{pair[:4]}", f"u{pair[4:]}"], [f"U{point:08X}"]]
    return codes


def _percent(char: str) -> str:
    """Match `char` percent-encoded as UTF-8."""
    return "".join(f"%{_hex(f'{byte:02X}')}" for byte in char.encode())


def _hex(digits: str) -> str:
    """Match upper-case hex `digits` in either case."""
    return "".join(f"[{d}{d.lower()}]" if d.isalpha() else d for d in digits)
