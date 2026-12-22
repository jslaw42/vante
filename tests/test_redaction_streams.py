"""Secrets split across chunks are redacted wherever the boundary falls (ADR-0014)."""

from collections.abc import Iterator
from itertools import combinations

import pytest

from vante.redaction import Redactor

SECRETS = {
    "keys.a": "ABCDEFGH",
    "keys.b": "EFGHIJKL",  # overlaps the end of `keys.a`
    "keys.long": "ABCDEFGHxyz",  # starts with `keys.a`
    "keys.url": "p+ss/w rd",
    "keys.wide": "clé-€-😀-key",
}

CASES = [
    ("x ABCDEFGH y", "x [REDACTED:keys.a] y"),
    ("ABCDEFGHIJKL", "[REDACTED:keys.a]"),
    ("ABCDEFGHxyzABCDEFGHxy", "[REDACTED:keys.long][REDACTED:keys.a]xy"),
    ("q=p%2Bss%2fw+rd&r", "q=[REDACTED:keys.url]&r"),
    ("é clé-€-😀-key €", "é [REDACTED:keys.wide] €"),
    ("cl%C3%A9-%e2%82%ac-😀-key", "[REDACTED:keys.wide]"),
    ("ABCDEFG ABCDEFGp+ss/w r", "ABCDEFG ABCDEFGp+ss/w r"),  # only parts of secrets
]


def _splits[T: (str, bytes)](data: T) -> Iterator[list[T]]:
    """`data` cut at every position and every pair of positions, and into single elements."""
    ends = range(len(data) + 1)
    yield from ([data[:i], data[i:]] for i in ends)
    yield from ([data[:i], data[i:j], data[j:]] for i, j in combinations(ends, 2))
    yield [data[i : i + 1] for i in range(len(data))]


@pytest.mark.parametrize(("text", "expected"), CASES)
def test_a_text_stream_is_redacted_wherever_it_is_split(text: str, expected: str) -> None:
    redactor = Redactor(SECRETS)

    assert redactor.redact_text(text) == expected
    for chunks in _splits(text):
        assert "".join(redactor.redact_text_chunks(chunks)) == expected, chunks


@pytest.mark.parametrize(("text", "expected"), CASES)
def test_a_byte_stream_is_redacted_wherever_it_is_split(text: str, expected: str) -> None:
    redactor = Redactor(SECRETS)
    data = b"\xff" + text.encode() + b"\x00\xc3"  # not valid UTF-8
    shown = b"\xff" + expected.encode() + b"\x00\xc3"

    assert redactor.redact_bytes(data) == shown
    for chunks in _splits(data):
        assert b"".join(redactor.redact_chunks(chunks)) == shown, chunks
