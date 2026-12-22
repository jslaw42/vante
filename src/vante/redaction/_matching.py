"""Find secrets in text or bytes and replace them, whole or as a stream (ADR-0014).

`Matcher` is the one algorithm for both. It is built from secrets that `Redactor` has already
chosen, so nothing here reads config or knows the minimum length.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import quote


@dataclass(frozen=True, slots=True)
class Matcher[T: (str, bytes)]:
    """Replaces a fixed set of secrets in text, or in bytes."""

    pattern: re.Pattern[T]
    """Any of the secrets, longest first."""
    secrets: tuple[tuple[re.Pattern[T], T], ...]
    """Each secret's own pattern and placeholder, in `pattern`'s order, to name the one a
    match is of."""
    overlap: int
    """How many bytes one match can span, less one: what a chunk boundary can split. No
    match has more characters than bytes, so it covers text too."""
    join: Callable[[Iterable[T]], T]
    """``"".join`` or ``b"".join``."""

    def redact(self, data: T) -> T:
        """`data` with every secret replaced by its placeholder."""
        return self.redact_before(data, len(data))[0]

    def redact_before(self, data: T, cutoff: int) -> tuple[T, T]:
        """Redact `data` as far as it is decided, and return that and the undecided rest.

        More data may follow. A match starting before `cutoff` is wholly in `data`; one
        starting after it may not be yet.
        """
        start = 0
        undecided = cutoff
        parts: list[T] = []
        for span_start, span_end, match in self._spans(data):
            if span_end > cutoff:
                # Another match starting past the cutoff could still extend this span.
                undecided = min(span_start, cutoff)
                break
            parts.append(data[start:span_start])
            parts.append(self._placeholder(match))
            start = span_end
        parts.append(data[start:undecided])
        return self.join(parts), data[max(start, undecided) :]

    def _spans(self, data: T) -> Iterator[tuple[int, int, re.Match[T]]]:
        """``(start, end, first match)`` for each run of overlapping secrets in `data`.

        Matches don't overlap, so a secret starting inside another one's match, and ending
        past it, extends the run; the run is redacted whole, under the first secret's key.
        """
        pos = 0
        while (match := self.pattern.search(data, pos)) is not None:
            start, end = match.span()
            inner = start + 1
            while inner < end:
                if (extension := self.pattern.match(data, inner)) is not None:
                    end = max(end, extension.end())
                inner += 1
            yield start, end, match
            pos = end

    def _placeholder(self, match: re.Match[T]) -> T:
        # The first secret matching the whole match is the alternative `pattern` chose.
        # Capturing groups would say which directly, but make matching several times slower.
        return next(shown for secret, shown in self.secrets if secret.fullmatch(match[0]))


class StreamRedactor[T: (str, bytes)]:
    """Incrementally redact streamed chunks, holding back enough to cover the longest secret
    that could span a chunk boundary. Without a `matcher`, chunks pass straight through."""

    def __init__(self, matcher: Matcher[T] | None, empty: T) -> None:
        self._matcher = matcher
        self._empty = empty
        self._pending = empty

    def feed(self, chunk: T) -> T:
        """Accept the next `chunk` and return the prefix that is safe to emit now."""
        if self._matcher is None or not chunk:
            return chunk
        data = self._matcher.join((self._pending, chunk))
        cutoff = max(0, len(data) - self._matcher.overlap)
        safe, self._pending = self._matcher.redact_before(data, cutoff)
        return safe

    def flush(self) -> T:
        """Redact and return what is still held back at the end of the stream."""
        pending, self._pending = self._pending, self._empty
        return pending if self._matcher is None else self._matcher.redact(pending)


class Matchers(NamedTuple):
    """The same secrets' matchers for text and for UTF-8 bytes."""

    text: Matcher[str]
    data: Matcher[bytes]


def compile_matchers(secrets: Mapping[str, str]) -> Matchers:
    """The matchers for text and for UTF-8 bytes that replace each of `secrets`, a mapping
    from value to config key that must not be empty."""
    # Longest first, so a secret that starts with another one is matched whole.
    ordered = sorted(secrets.items(), key=lambda item: (-len(item[0]), item[1]))
    patterns = [(_pattern(value), f"[REDACTED:{key}]") for value, key in ordered]
    overlap = max(_longest_match(value) for value in secrets) - 1
    text = Matcher(
        re.compile("|".join(pattern for pattern, _ in patterns)),
        tuple((re.compile(pattern), shown) for pattern, shown in patterns),
        overlap,
        "".join,
    )
    data = Matcher(
        re.compile("|".join(pattern for pattern, _ in patterns).encode()),
        tuple((re.compile(pattern.encode()), shown.encode()) for pattern, shown in patterns),
        overlap,
        b"".join,
    )
    return Matchers(text, data)


def _escapes(char: str) -> list[str]:
    """How a URL may percent-encode `char`, hex digits in either case, or none if it needn't.

    Covers `urllib.parse.quote` whatever its ``safe`` characters, and `quote_plus`, which
    also turns a space into ``+``.
    """
    if quote(char, safe="") == char:
        return []
    escape = "".join(
        "%" + "".join(f"[{d}{d.lower()}]" if d.isalpha() else d for d in f"{byte:02X}")
        for byte in char.encode()
    )
    return [escape, r"\+"] if char == " " else [escape]


def _pattern(value: str) -> str:
    """Match `value` as it is or with any of its characters percent-encoded."""
    parts: list[str] = []
    for char in value:
        escapes = _escapes(char)
        parts.append(f"(?:{'|'.join([re.escape(char), *escapes])})" if escapes else re.escape(char))
    return "".join(parts)


def _longest_match(value: str) -> int:
    """The most UTF-8 bytes `_pattern(value)` can match: three per encoded byte."""
    return sum(len(char.encode()) * (3 if _escapes(char) else 1) for char in value)
