"""Secrets that `repr`, JSON or a library's shortening rewrites are redacted (ADR-0014)."""

import json
import reprlib
import time
import traceback
from collections.abc import Callable
from typing import override
from urllib.parse import quote

import pytest
from pydantic import BaseModel, ValidationError

from vante.redaction import Redactor, redact_exception

SHOWN = "[REDACTED:keys.demo]"

SECRETS = [
    "fake\\secret-123456",
    "\\fake\\\\secret\\",
    "fake'secret\"123",
    "fake/secret+12 3==",
    "fake\n\r\t\b\fsecret\x00\x1b\x7f",
    "fàke-€-😀-\x85secret",
    "fake\\nsecret\\u0041\\x41",  # looks escaped, but these are its characters
]


def _slashes_escaped(value: str) -> str:
    return json.dumps(value).replace("/", "\\/")


ESCAPES: list[Callable[[str], str]] = [
    repr,
    ascii,
    json.dumps,
    lambda value: json.dumps(value, ensure_ascii=False),
    _slashes_escaped,
    lambda value: repr(value.encode()),
    lambda value: repr({"key": value, "other": "'"}),
    lambda value: repr(repr(value)),
    lambda value: json.dumps(json.dumps(value)),
    lambda value: repr(json.dumps(value)),
    lambda value: json.dumps(repr(value)),
    lambda value: repr(quote(value)),
]


@pytest.mark.parametrize("secret", SECRETS)
@pytest.mark.parametrize("escape", ESCAPES)
def test_an_escaped_secret_is_redacted_in_text_bytes_and_streams(
    secret: str, escape: Callable[[str], str]
) -> None:
    redactor = Redactor({"keys.demo": secret})
    text = f"before {escape(secret)} after"

    shown = redactor.redact_text(text)

    assert shown.count(SHOWN) == 1
    # Around the placeholder only the escapes' own quotes are left, and the dict's other text.
    left = shown.replace(SHOWN, "").translate(str.maketrans("", "", "'\"\\"))
    assert left in ("before  after", "before b after", "before {key: , other: } after")
    assert redactor.redact_bytes(text.encode()) == shown.encode()
    data = text.encode()
    for cut in range(len(text) + 1):
        assert "".join(redactor.redact_text_chunks([text[:cut], text[cut:]])) == shown
    for cut in range(len(data) + 1):
        assert b"".join(redactor.redact_chunks([data[:cut], data[cut:]])) == shown.encode()
    assert "".join(redactor.redact_text_chunks(text)) == shown


@pytest.mark.parametrize("escape", ["\\x{}", "\\u00{}", "\\\\x{}", "\\\\u00{}"])
def test_hex_escapes_are_redacted_in_either_case(escape: str) -> None:
    redactor = Redactor({"keys.demo": "fake\x1fsecret"})
    lower, upper = (f"fake{escape.format(digits)}secret" for digits in ("1f", "1F"))

    assert redactor.redact_text(f"a {lower} b {upper}") == f"a {SHOWN} b {SHOWN}"


def test_a_quote_escaped_by_repr_and_then_by_an_html_safe_encoder_is_redacted() -> None:
    redactor = Redactor({"keys.demo": "fake'sec\"ret12"})
    text = json.dumps(repr("fake'sec\"ret12")).replace("'", "\\u0027")

    assert redactor.redact_text(text) == f'"\\u0027{SHOWN}\\u0027"'


def test_a_short_secret_is_not_redacted_because_its_escaped_form_is_longer() -> None:
    redactor = Redactor({"keys.short": "a\\b'c\nd"})

    assert redactor.redact_text(repr("a\\b'c\nd")) == repr("a\\b'c\nd")


def test_an_error_quoting_a_secret_with_repr_is_redacted() -> None:
    secret = "fake\\secret-123456"  # noqa: S105 -- a fake
    redactor = Redactor({"keys.demo": secret})

    class QuotingError(Exception):
        @override
        def __str__(self) -> str:
            return repr({"password": secret})

    for error in (ValueError(f"bad value {secret!r}"), QuotingError()):
        shown = "".join(traceback.format_exception(redact_exception(error, redactor)))
        assert "secret-123456" not in shown
        assert SHOWN in shown


class _Model(BaseModel):
    number: int


def _pydantic_error(value: str) -> str:
    with pytest.raises(ValidationError) as caught:
        _Model.model_validate({"number": value})
    return str(caught.value)


@pytest.mark.parametrize("shorten", [reprlib.repr, _pydantic_error])
@pytest.mark.parametrize("length", [29, 31, 50, 51, 64, 200])
@pytest.mark.parametrize("special", ["", "\\", "'"])
def test_a_secret_shortened_in_the_middle_is_redacted(
    shorten: Callable[[str], str], length: int, special: str
) -> None:
    secret = ("fake" + special + "".join(f"{i:03}" for i in range(length)))[:length]
    redactor = Redactor({"keys.demo": secret})
    text = shorten(secret)

    shown = redactor.redact_text(text)

    assert shown.count(SHOWN) == 1
    assert secret[:8] not in shown
    assert secret[-8:] not in shown
    assert "..." not in shown
    assert "".join(redactor.redact_text_chunks(text)) == shown
    assert b"".join(redactor.redact_chunks([text.encode()])) == shown.encode()


@pytest.mark.parametrize(
    ("secret", "text"),
    [
        ("fake-secret-01234567", "fake-secret...01234567"),  # all but one character
        ("fake-secret-01234567", "fake-sec…01234567"),
        ("fake1234" + "é" * 20 + "ü" * 20 + "12345678", f"fake1234{'é' * 17}...{'ü' * 16}12345678"),
        ("\n" * 8 + "fake-secret-in-the-middle" + "\n" * 8, r"\\n" * 8 + "fake...dle" + r"\\n" * 8),
    ],
)
def test_a_secret_shortened_at_any_place_is_redacted(secret: str, text: str) -> None:
    redactor = Redactor({"keys.demo": secret})
    data = text.encode()

    assert redactor.redact_text(text) == SHOWN
    assert redactor.redact_bytes(data) == SHOWN.encode()
    assert "".join(redactor.redact_text_chunks(text)) == SHOWN
    single_bytes = [data[i : i + 1] for i in range(len(data))]
    assert b"".join(redactor.redact_chunks(single_bytes)) == SHOWN.encode()


@pytest.mark.parametrize(
    "text",
    [
        "fake-sec...",  # only one end
        "fake...6789",  # a mask, with fewer than 8 characters at each end
        "fake-sec and 23456789",  # both ends, but no ellipsis
        "fake-sec\n...\n23456789",  # on separate lines
    ],
)
def test_text_showing_only_parts_of_a_secret_is_unchanged(text: str) -> None:
    redactor = Redactor({"keys.demo": "fake-secret-0123456789"})

    assert redactor.redact_text(text) == text


def test_escapes_that_are_not_the_secrets_are_unchanged() -> None:
    redactor = Redactor({"keys.demo": "fake\\secret'12\n3"})
    text = r"C:\\fake\\secrets it\'s \n \x5c \u005c fake\nsecret'12\n3 fake\\secret'12\t3 %5C"

    assert redactor.redact_text(text) == text
    assert redactor.redact_bytes(text.encode()) == text.encode()


@pytest.mark.parametrize("secret", ["\\" * 40, "\\'" * 20, "\\%5C" * 10, "\\\n" * 20])
def test_near_misses_of_a_secret_full_of_escapes_take_no_exponential_time(secret: str) -> None:
    redactor = Redactor({"keys.demo": secret + "end"})
    text = "".join(escape(secret) for escape in ESCAPES) * 5

    started = time.perf_counter()
    assert redactor.redact_text(text) == text
    # Takes milliseconds. Dividing one run of backslashes in every way would never finish.
    assert time.perf_counter() - started < 5
