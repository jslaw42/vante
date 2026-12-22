import pytest

from vante.schema import (
    InvalidIdentifierError,
    normalize_account,
    normalize_certificate,
    normalize_domain,
    normalize_email,
    normalize_ip,
    normalize_netblock,
    normalize_phone,
    normalize_url,
    normalize_username,
)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("example.com", "example.com"),
        ("Example.COM", "example.com"),
        ("example.com.", "example.com"),
        ("  example.com  ", "example.com"),
        ("bücher.example", "xn--bcher-kva.example"),
        ("BÜCHER.example", "xn--bcher-kva.example"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("faß.de", "xn--fa-hia.de"),  # IDNA 2008: no transitional ß -> ss mapping
        ("bücher。example", "xn--bcher-kva.example"),  # ideographic full stop
        ("_dmarc.example.com", "_dmarc.example.com"),  # service labels are real DNS names
        ("localhost", "localhost"),
    ],
)
def test_domain_key_is_lowercase_punycode_without_trailing_dot(value: str, key: str) -> None:
    assert normalize_domain(value) == key


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        "example..com",
        ".example.com",
        "exa mple.com",
        "-example.com",
        "example-.com",
        "xn--zzzz.com",
        "a" * 64 + ".com",
        ".".join(["a" * 63] * 4),
        "192.0.2.1",
        "example.com/path",
    ],
)
def test_domain_rejects_invalid_names(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_domain(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("jane@acme.com", "jane@acme.com"),
        ("Jane.Doe@ACME.com", "jane.doe@acme.com"),
        ("  jane@acme.com ", "jane@acme.com"),
        ("jane@acme.com.", "jane@acme.com"),
        ("jane+osint@acme.com", "jane+osint@acme.com"),
        ("jane@bücher.example", "jane@xn--bcher-kva.example"),
        ("Jürgen@bücher.example", "jürgen@xn--bcher-kva.example"),
    ],
)
def test_email_key_is_lowercase_with_punycode_domain(value: str, key: str) -> None:
    assert normalize_email(value) == key


@pytest.mark.parametrize(
    "value",
    ["", "jane", "@acme.com", "jane@", "jane@@acme.com", "ja ne@acme.com", "jane@acme..com"],
)
def test_email_rejects_invalid_addresses(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_email(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("192.0.2.1", "192.0.2.1"),
        (" 192.0.2.1 ", "192.0.2.1"),
        ("2001:DB8::1", "2001:db8::1"),
        ("2001:0db8:0000:0000:0000:0000:0000:0001", "2001:db8::1"),
        # IPv4-mapped IPv6 stays IPv6, in the RFC 5952 section 5 form on every Python.
        ("::ffff:192.0.2.1", "::ffff:192.0.2.1"),
        ("::FFFF:C000:0201", "::ffff:192.0.2.1"),
    ],
)
def test_ip_key_is_canonical_text_form(value: str, key: str) -> None:
    assert normalize_ip(value) == key


@pytest.mark.parametrize(
    "value",
    ["", "example.com", "192.0.2", "192.0.2.256", "192.0.2.01", "192.0.2.0/24", "fe80::1%eth0"],
)
def test_ip_rejects_invalid_addresses(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_ip(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("192.0.2.0/24", "192.0.2.0/24"),
        (" 192.0.2.0/24 ", "192.0.2.0/24"),
        ("192.0.2.1/32", "192.0.2.1/32"),
        ("2001:DB8::/32", "2001:db8::/32"),
        ("2001:db8:0:0::/64", "2001:db8::/64"),
        ("::ffff:192.0.2.0/120", "::ffff:192.0.2.0/120"),
        ("AS13335", "AS13335"),
        ("as13335", "AS13335"),
        ("AS4294967295", "AS4294967295"),
    ],
)
def test_netblock_key_is_canonical_cidr_or_asn(value: str, key: str) -> None:
    assert normalize_netblock(value) == key


@pytest.mark.parametrize(
    "value",
    [
        "",
        "192.0.2.1/24",  # host bits set: a CIDR with an address in it, not a netblock
        "192.0.2.0",  # no prefix length: that is an IP
        "192.0.2.0/33",
        "13335",
        "AS",
        "AS013335",
        "AS4294967296",
        "AS-13335",
        "ASN13335",
    ],
)
def test_netblock_rejects_invalid_cidrs_and_asns(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_netblock(value)


SHA256 = "5e5a1b6f3c2d4e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f"


@pytest.mark.parametrize(
    "value",
    [
        SHA256,
        SHA256.upper(),
        ":".join(SHA256[i : i + 2] for i in range(0, 64, 2)).upper(),
        f"  {SHA256}  ",
    ],
)
def test_certificate_key_is_lowercase_sha256_hex_without_colons(value: str) -> None:
    assert normalize_certificate(value) == SHA256


@pytest.mark.parametrize(
    "value",
    [
        "",
        SHA256[:-2],  # too short
        SHA256[:40],  # a SHA-1 fingerprint
        SHA256 + "00",
        SHA256[:-1] + "g",
        "sha256:" + SHA256,
    ],
)
def test_certificate_rejects_anything_but_a_sha256_fingerprint(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_certificate(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("https://example.com/", "https://example.com/"),
        ("HTTPS://Example.COM/Path?Q=1#frag", "https://example.com/Path?Q=1"),
        ("http://example.com:80/a", "http://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://example.com:8443/a", "https://example.com:8443/a"),
        ("https://example.com", "https://example.com/"),  # empty http(s) path is "/"
        ("https://example.com./a", "https://example.com/a"),
        ("https://bücher.example/straße", "https://xn--bcher-kva.example/straße"),
        ("https://example.com/a%2Fb/../c?x=%20&y", "https://example.com/a%2Fb/../c?x=%20&y"),
        ("http://[2001:DB8::1]:8080/x", "http://[2001:db8::1]:8080/x"),
        ("http://192.0.2.1/", "http://192.0.2.1/"),
        ("https://user:Pass@Example.com/", "https://user:Pass@example.com/"),
        ("ftp://files.example.com:21/pub", "ftp://files.example.com/pub"),
        ("https://example.com/a?", "https://example.com/a?"),  # empty query is kept
        ("https://example.com/a?#frag", "https://example.com/a?"),
    ],
)
def test_url_key_normalizes_scheme_and_host_and_keeps_path_and_query(value: str, key: str) -> None:
    assert normalize_url(value) == key


@pytest.mark.parametrize(
    "value",
    [
        "",
        "example.com",
        "/relative/path",
        "https://",
        "https:///path",
        "https://exa mple.com/",
        "https://example.com/a b",
        "https://example.com:99999/",
        "https://example.com:port/",
        "mailto:jane@acme.com",
        "javascript:alert(1)",
        "http://[fe80::1%25eth0]/",
        "http://[::1/",
        "http://[192.0.2.1]/",
    ],
)
def test_url_rejects_values_without_a_valid_scheme_and_host(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_url(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("+14155550123", "+14155550123"),
        ("+1 (415) 555-0123", "+14155550123"),
        ("+49 30.1234.5678", "+493012345678"),
        (" +44 20 7946 0958 ", "+442079460958"),
        ("+999999999999999", "+999999999999999"),  # 15 digits, the E.164 maximum
    ],
)
def test_phone_key_is_e164(value: str, key: str) -> None:
    assert normalize_phone(value) == key


@pytest.mark.parametrize(
    "value",
    [
        "",
        "+",
        "4155550123",  # no country code: vante infers no region
        "(415) 555-0123",
        "00 49 30 12345678",
        "+0 30 12345678",
        "+1 415 555 0123 ext. 4",
        "+1/415/5550123",
        "+1234567890123456",  # 16 digits
        "++14155550123",
    ],
)
def test_phone_rejects_anything_but_e164(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_phone(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("jdoe", "jdoe"),
        ("JDoe", "jdoe"),
        ("  jdoe ", "jdoe"),
        ("@jdoe", "jdoe"),
        ("Jürgen_42", "jürgen_42"),
        ("Straße", "strasse"),  # casefolded, not just lowercased
        ("j.doe-1", "j.doe-1"),
    ],
)
def test_username_key_is_the_casefolded_bare_handle(value: str, key: str) -> None:
    assert normalize_username(value) == key


@pytest.mark.parametrize("value", ["", "@", "j doe", "jd\noe", "jd\x00oe", "github:jdoe", "@@jdoe"])
def test_username_rejects_values_that_are_not_a_bare_handle(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_username(value)


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("github:12345", "github:12345"),
        ("GitHub:12345", "github:12345"),
        (" github:12345 ", "github:12345"),
        # Account IDs keep their case: platforms such as YouTube use case-sensitive IDs.
        ("youtube:UCxyz-AbC", "youtube:UCxyz-AbC"),
        ("mastodon.social:109876", "mastodon.social:109876"),
        ("matrix:@jdoe:matrix.org", "matrix:@jdoe:matrix.org"),
    ],
)
def test_account_key_is_lowercased_platform_and_account_id(value: str, key: str) -> None:
    assert normalize_account(value) == key


@pytest.mark.parametrize(
    "value",
    [
        "",
        "github",
        "github:",
        ":12345",
        "git hub:12345",
        "github:123 45",
        "-github:1",
        "\u212aey:123",  # KELVIN SIGN lowercases to ASCII "k"; must not collide with key:123
    ],
)
def test_account_rejects_values_without_platform_and_account_id(value: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        normalize_account(value)
