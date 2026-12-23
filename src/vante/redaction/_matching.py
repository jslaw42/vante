"""Find secrets in text or bytes and replace them, whole or as a stream (ADR-0014).

`Matcher` is the one algorithm for both. It is built from secrets that `Redactor` has already
chosen, so nothing here reads config or knows the minimum length.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from vante.redaction._spelling import longest_spelling, spelled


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


def _pattern(value: str) -> str:
    """Match `value` in any spelling, or shortened in the middle if both its ends show."""
    ends = _shortened_ends(value)
    if ends is None:
        return spelled(value)
    skipped = f".{{0,{ends.gap}}}?"
    shortened = rf"{skipped}(?:\.\.\.|…){skipped}{spelled(ends.tail)}"
    # Trying both only after the head they share keeps the search fast.
    return f"{spelled(ends.head)}(?:{spelled(value[len(ends.head) :])}|{shortened})"


def _longest_match(value: str) -> int:
    """The most UTF-8 bytes `_pattern(value)` can match."""
    whole = longest_spelling(value)
    ends = _shortened_ends(value)
    if ends is None:
        return whole
    # The ellipsis is three bytes, as dots or as one character. In text, a skipped character
    # can be several bytes, but there the overlap counts characters.
    shortened = longest_spelling(ends.head) + longest_spelling(ends.tail) + 2 * ends.gap + 3
    return max(whole, shortened)


_SHOWN_END = 8
"""How many characters must show at each end of a shortened secret. Fewer could be a key's
well-known prefix, or a mask that a service made on purpose."""

_MAX_SHORTENED_GAP = 24
"""The most characters to skip between a shown end and the ellipsis, escapes counted as
written. `reprlib` and pydantic show at most 25 characters at either end, quote included."""


class _ShortenedEnds(NamedTuple):
    """What must show of a shortened secret."""

    head: str
    tail: str
    gap: int
    """How much more may show between either end and the ellipsis: any text on the same line,
    in characters, or in bytes when matching bytes."""


def _shortened_ends(value: str) -> _ShortenedEnds | None:
    """The ends a shortened `value` must show, or None if it is too short for both."""
    split = _SHOWN_END
    # A run of backslashes is matched together with the character after it.
    while value[split - 1 : split] == "\\":
        split += 1
    if len(value) < split + _SHOWN_END:
        return None
    # No more can show than the middle holds. The widest character's size makes the limit
    # long enough for bytes too.
    widest = max(len(char.encode()) for char in value)
    middle = longest_spelling(value[split:-_SHOWN_END])
    return _ShortenedEnds(
        value[:split], value[-_SHOWN_END:], min(_MAX_SHORTENED_GAP * widest, middle)
    )
