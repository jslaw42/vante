"""What a redactor replaces in text, bytes and attributes (ADR-0014)."""

import pytest
from pydantic import JsonValue

from vante.redaction import MIN_SECRET_LENGTH, Redactor


def test_replaces_configured_secrets_with_config_path_placeholder() -> None:
    redactor = Redactor(
        {
            "providers.anthropic.api_key": "sk-ant-api03-verysecretvalue",
            "keys.shodan": "shodan-key-987654321",
        }
    )

    text = (
        "request to https://api.shodan.io?key=shodan-key-987654321 "
        "with auth sk-ant-api03-verysecretvalue failed"
    )

    assert redactor.redact_text(text) == (
        "request to https://api.shodan.io?key=[REDACTED:keys.shodan] "
        "with auth [REDACTED:providers.anthropic.api_key] failed"
    )


def test_ignores_values_shorter_than_eight_characters() -> None:
    assert MIN_SECRET_LENGTH == 8
    redactor = Redactor(
        {
            "keys.too_short": "1234567",
            "keys.just_long_enough": "12345678",
        }
    )

    assert redactor.redact_text("short=1234567 exact=12345678") == (
        "short=1234567 exact=[REDACTED:keys.just_long_enough]"
    )


def test_replaces_longest_matches_first_and_handles_regex_metacharacters() -> None:
    redactor = Redactor(
        {
            "keys.base": "secret+key",
            "keys.extended": "secret+key[v2].*",
            "keys.duplicate_b": "shared-secret-value",
            "keys.duplicate_a": "shared-secret-value",
        }
    )

    assert redactor.redact_text("a=secret+key[v2].* b=secret+key c=shared-secret-value") == (
        "a=[REDACTED:keys.extended] b=[REDACTED:keys.base] c=[REDACTED:keys.duplicate_a]"
    )


def test_also_redacts_percent_encoded_form_of_secrets_but_never_short_ones() -> None:
    redactor = Redactor(
        {
            "keys.special": "sec+ret/key=123",
            "keys.short_special": "a/b/c",
        }
    )

    assert redactor.redact_text(
        "raw=sec+ret/key=123 enc=sec%2Bret%2Fkey%3D123 short=a%2Fb%2Fc"
    ) == ("raw=[REDACTED:keys.special] enc=[REDACTED:keys.special] short=a%2Fb%2Fc")


def test_add_registers_new_secret_and_ignores_short_values() -> None:
    redactor = Redactor()
    assert redactor.is_empty

    redactor.add("keys.short", "tiny")
    assert redactor.is_empty

    redactor.add("keys.shodan", "shodan-keychain-9999")
    assert not redactor.is_empty
    assert redactor.redact_text("got shodan-keychain-9999") == "got [REDACTED:keys.shodan]"


def test_redact_bytes_redacts_exact_matches_in_text_and_binary_data() -> None:
    redactor = Redactor({"keys.shodan": "shodan-secret-12345"})

    text_bytes = b'{"url": "https://api.shodan.io?key=shodan-secret-12345"}\n'
    assert redactor.redact_bytes(text_bytes) == (
        b'{"url": "https://api.shodan.io?key=[REDACTED:keys.shodan]"}\n'
    )

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\xff\xfeshodan-secret-12345"
    assert redactor.redact_bytes(png_bytes) == png_bytes.replace(
        b"shodan-secret-12345", b"[REDACTED:keys.shodan]"
    )


def test_redact_attributes_and_value_recurse_through_keys_and_nested_containers() -> None:
    redactor = Redactor({"keys.hibp": "hibp-secret-token-42"})

    attributes: dict[str, JsonValue] = {
        "header": "hibp-secret-token-42",
        "url:hibp-secret-token-42": ["ok", {"nested": "prefix hibp-secret-token-42"}],
        "count": 3,
        "score": 0.95,
        "verified": True,
        "empty": None,
    }
    assert redactor.redact_attributes(attributes) == {
        "header": "[REDACTED:keys.hibp]",
        "url:[REDACTED:keys.hibp]": ["ok", {"nested": "prefix [REDACTED:keys.hibp]"}],
        "count": 3,
        "score": 0.95,
        "verified": True,
        "empty": None,
    }

    assert redactor.redact_value(("hibp-secret-token-42", b"hibp-secret-token-42", 7)) == (
        "[REDACTED:keys.hibp]",
        b"[REDACTED:keys.hibp]",
        7,
    )


@pytest.mark.parametrize(
    "shown",
    [
        "AbCd+EfGh/IjKl==",  # the value itself
        "AbCd%2BEfGh/IjKl%3D%3D",  # quote(value): "/" is safe by default
        "AbCd%2BEfGh%2FIjKl%3D%3D",  # quote(value, safe=""), and quote_plus with no spaces
        "AbCd%2bEfGh%2fIjKl%3d%3d",  # lowercase hex escapes
        "AbCd%2bEfGh/IjKl%3D%3d",  # mixed
    ],
)
def test_redacts_percent_encoded_forms_of_a_secret(shown: str) -> None:
    redactor = Redactor({"keys.demo": "AbCd+EfGh/IjKl=="})

    assert redactor.redact_text(f"https://api.example/{shown}?x=1") == (
        "https://api.example/[REDACTED:keys.demo]?x=1"
    )
    assert redactor.redact_bytes(f"key={shown}".encode()) == b"key=[REDACTED:keys.demo]"


def test_redacts_a_secret_with_spaces_encoded_by_quote_plus() -> None:
    redactor = Redactor({"keys.demo": "pass phrase/with+plus"})

    assert redactor.redact_text("q=pass+phrase%2Fwith%2Bplus") == "q=[REDACTED:keys.demo]"


def test_overlapping_secrets_are_redacted_whole() -> None:
    redactor = Redactor({"keys.a": "ABCDEFGH", "keys.b": "EFGHIJKL"})

    assert redactor.redact_text("x ABCDEFGHIJKL y") == "x [REDACTED:keys.a] y"
    assert (
        redactor.redact_text("x EFGHIJKLMN ABCDEFGH") == "x [REDACTED:keys.b]MN [REDACTED:keys.a]"
    )
    assert redactor.redact_bytes(b"\xffABCDEFGHIJKL") == b"\xff[REDACTED:keys.a]"
    assert b"".join(redactor.redact_chunks([b"ABCDEF", b"GHIJ", b"KL!"])) == (b"[REDACTED:keys.a]!")


def test_redact_text_chunks_and_text_stream_catch_secrets_split_across_chunks() -> None:
    key_val = "sk-ant-split-secret-12345"
    redactor = Redactor(
        {
            "providers.anthropic.api_key": key_val,
            "keys.a": "ABCDEFGH",
            "keys.b": "EFGHIJKL",
        }
    )
    text = f"prefix {key_val} middle ABCDEFGHIJKL suffix"
    pieces = [text[i : i + 4] for i in range(0, len(text), 4)]

    out_chunks = list(redactor.redact_text_chunks(pieces))
    assert all(key_val not in chunk for chunk in out_chunks)
    assert "".join(out_chunks) == (
        "prefix [REDACTED:providers.anthropic.api_key] middle [REDACTED:keys.a] suffix"
    )

    # Verify incremental feed/flush holds back ambiguous tail and flushes cleanly at end.
    stream = redactor.text_stream()
    emitted: list[str] = []
    for piece in pieces:
        safe = stream.feed(piece)
        if safe:
            emitted.append(safe)
    tail = stream.flush()
    if tail:
        emitted.append(tail)
    assert all(key_val not in chunk for chunk in emitted)
    assert "".join(emitted) == "".join(out_chunks)

    # Empty redactor passes chunks straight through.
    empty = Redactor()
    assert list(empty.redact_text_chunks(["ab", "cd"])) == ["ab", "cd"]
