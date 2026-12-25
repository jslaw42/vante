"""The normalization of hard identifiers, one pure function for each type (ADR-0017)."""

import ipaddress
import re
from collections.abc import Callable
from urllib.parse import urlsplit

import idna

from vante.schema.entities._types import EntityType, InvalidIdentifierError

_DNS_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_MAX_DOMAIN_LENGTH = 253
_MAX_LOCAL_PART_LENGTH = 64
_ASN = re.compile(r"[Aa][Ss](0|[1-9][0-9]*)")
_MAX_ASN = 2**32 - 1
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_URL_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")
_PHONE_SEPARATORS = re.compile(r"[\s().-]")
_E164 = re.compile(r"\+[1-9][0-9]{1,14}")
_NOT_IN_HANDLE = frozenset("@:/")
_PLATFORM = re.compile(r"[a-z0-9][a-z0-9._-]*")
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443, "ftp": 21}


def normalize_domain(value: str) -> str:
    """Normalize a domain name to lowercase ASCII without the trailing dot.

    The name is mapped with UTS #46 (non-transitional, so `faß.de` keeps its
    `ß`) and every non-ASCII label is encoded to punycode with IDNA 2008.
    ASCII labels may contain letters, digits, hyphens and underscores, because
    service names such as `_dmarc.example.com` are real DNS names; a label may
    not start or end with a hyphen. `xn--` labels must be valid A-labels.
    IP addresses are rejected: they are IP entities, not domains.
    """
    text = value.strip()
    if not text or any(char.isspace() for char in text):
        raise InvalidIdentifierError(f"not a domain name: {value!r}")
    try:
        mapped = idna.uts46_remap(text, std3_rules=False, transitional=False)
    except idna.IDNAError as error:
        raise InvalidIdentifierError(f"not a domain name: {value!r}: {error}") from error
    mapped = mapped.removesuffix(".")
    labels = [_normalize_label(label, value) for label in mapped.split(".")]
    key = ".".join(labels)
    if len(key) > _MAX_DOMAIN_LENGTH:
        raise InvalidIdentifierError(f"domain name longer than 253 characters: {value!r}")
    if _is_ip_address(key):
        raise InvalidIdentifierError(f"an IP address, not a domain name: {value!r}")
    return key


def normalize_email(value: str) -> str:
    """Normalize an email address: lowercase it and punycode the domain.

    The whole address is lowercased, local part included. RFC 5321 lets a server
    treat the local part case-sensitively, but in practice mail providers don't,
    and keeping `Jane@` and `jane@` apart would miss far more merges than it
    prevents wrong ones. Provider-specific rewrites (dots or `+tags` at Gmail) are
    not applied: they would merge addresses that other providers keep apart.
    The domain part is normalized like a Domain. Addresses must contain exactly
    one `@`, so quoted local parts with an `@` in them are rejected.
    """
    text = value.strip()
    local, at, domain = text.partition("@")
    if not at or not local or "@" in domain or any(char.isspace() for char in local):
        raise InvalidIdentifierError(f"not an email address: {value!r}")
    if len(local) > _MAX_LOCAL_PART_LENGTH:
        raise InvalidIdentifierError(f"email local part longer than 64 characters: {value!r}")
    try:
        domain_key = normalize_domain(domain)
    except InvalidIdentifierError as error:
        raise InvalidIdentifierError(f"not an email address: {value!r}: {error}") from error
    return f"{local.lower()}@{domain_key}"


def normalize_ip(value: str) -> str:
    """Normalize an IPv4 or IPv6 address to its canonical text form.

    IPv4 is dotted decimal without leading zeros (which are rejected, since some
    tools read them as octal). IPv6 is the RFC 5952 compressed lowercase form. An
    IPv4-mapped IPv6 address stays IPv6 and is written `::ffff:192.0.2.1` as
    RFC 5952 section 5 recommends; the stdlib's `str()` changed this form in
    Python 3.13, so it is pinned here to keep keys stable across Python versions.
    Zone IDs (`fe80::1%eth0`) are rejected: they only mean something on one host.
    """
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError as error:
        raise InvalidIdentifierError(f"not an IP address: {value!r}") from error
    if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
        raise InvalidIdentifierError(f"IP address with a zone ID: {value!r}")
    return _format_ip(address)


def normalize_netblock(value: str) -> str:
    """Normalize a Netblock/ASN: a canonical CIDR block or an ASN as `AS<number>`.

    A CIDR must carry a prefix length and must not have host bits set:
    `192.0.2.1/24` is an address plus a mask, and silently turning it into
    `192.0.2.0/24` would assert a netblock no source named. Addresses are
    written as for IP entities. An ASN is `AS` (any case) plus the asplain
    number from 0 to 4294967295 without leading zeros; bare numbers and asdot
    notation are rejected.
    """
    text = value.strip()
    asn = _ASN.fullmatch(text)
    if asn is not None:
        number = int(asn[1])
        if number > _MAX_ASN:
            raise InvalidIdentifierError(f"ASN out of range: {value!r}")
        return f"AS{number}"
    if "/" not in text:
        raise InvalidIdentifierError(f"not a CIDR block or ASN: {value!r}")
    try:
        network = ipaddress.ip_network(text, strict=True)
    except ValueError as error:
        raise InvalidIdentifierError(f"not a CIDR block or ASN: {value!r}: {error}") from error
    return f"{_format_ip(network.network_address)}/{network.prefixlen}"


def normalize_certificate(value: str) -> str:
    """Normalize a Certificate to its SHA-256 fingerprint: 64 lowercase hex digits.

    The fingerprint is the SHA-256 of the DER-encoded certificate, as crt.sh and
    most tools print it. Colons between byte pairs and any letter case are
    accepted. Other hash algorithms (SHA-1, MD5) are rejected, because the same
    certificate would get two keys.
    """
    text = value.strip().replace(":", "").lower()
    if not _SHA256_HEX.fullmatch(text):
        raise InvalidIdentifierError(f"not a SHA-256 certificate fingerprint: {value!r}")
    return text


def normalize_url(value: str) -> str:
    """Normalize a URL: lowercase scheme and host, punycode host, no default port or fragment.

    The URL must be absolute with a host (`mailto:` and `javascript:` URLs are
    rejected). The host is normalized like a Domain, or like an IP when it is an
    address literal (IPv6 stays in brackets). The scheme's default port is
    dropped (80 for http and ws, 443 for https and wss, 21 for ftp), as is the
    fragment, which never reaches the server. An empty http(s) path becomes
    `/`, which RFC 9110 defines as the same resource. Userinfo, path and query
    (even an empty one, a bare `?`) are kept exactly as given, including
    percent-encoding and dot segments, because servers may treat any rewrite
    of them as a different resource.
    Whitespace and control characters anywhere in the URL are rejected.
    """
    text = value.strip()
    if not text or any(char.isspace() or not char.isprintable() for char in text):
        raise InvalidIdentifierError(f"not a URL: {value!r}")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as error:  # a malformed IPv6 literal or port
        raise InvalidIdentifierError(f"not a URL: {value!r}: {error}") from error
    scheme = parts.scheme.lower()
    host = parts.hostname
    if not _URL_SCHEME.fullmatch(scheme) or not parts.netloc or host is None or host == "":
        raise InvalidIdentifierError(f"not an absolute URL with a host: {value!r}")
    userinfo, at, _ = parts.netloc.rpartition("@")
    netloc = f"{userinfo}{at}{_normalize_url_host(host, value)}"
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc += f":{port}"
    path = parts.path
    if not path and scheme in {"http", "https"}:
        path = "/"
    # urlsplit can't tell `/a?` from `/a`, but RFC 3986 §6.2.3 keeps an empty query.
    has_query = "?" in text.partition("#")[0]
    query = f"?{parts.query}" if has_query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _normalize_url_host(host: str, value: str) -> str:
    try:
        if ":" in host:
            return f"[{normalize_ip(host)}]"
        if _is_ip_address(host):
            return normalize_ip(host)
        return normalize_domain(host)
    except InvalidIdentifierError as error:
        raise InvalidIdentifierError(f"not a URL: {value!r}: {error}") from error


def normalize_phone(value: str) -> str:
    """Normalize a phone number to E.164: `+`, a country code and at most 15 digits.

    Spaces, hyphens, dots and parentheses are stripped; anything else is
    rejected, including numbers without a `+` country code, the `00` dialling
    prefix and extensions. vante does no region inference, so a national number is
    invalid rather than guessed into a country.
    """
    text = _PHONE_SEPARATORS.sub("", value)
    if not _E164.fullmatch(text):
        raise InvalidIdentifierError(f"not an E.164 phone number: {value!r}")
    return text


def normalize_username(value: str) -> str:
    """Normalize a Username: the bare handle, casefolded.

    A Username has no platform, because the same handle is enumerated across
    platforms; the handle on one platform is an Account. One leading `@` is
    dropped (`@jdoe` is `jdoe`). The handle is casefolded rather than
    lowercased, so `Straße` and `STRASSE` share a key. Whitespace, control
    characters, `@`, `:` and `/` are rejected: a value with them is an
    email address, an account or a URL, not a bare handle.
    """
    handle = value.strip().removeprefix("@")
    if not handle or any(
        char.isspace() or not char.isprintable() or char in _NOT_IN_HANDLE for char in handle
    ):
        raise InvalidIdentifierError(f"not a bare username handle: {value!r}")
    return handle.casefold()


# Append only (ADR-0032). A rebrand changes display_name, never the key.
_PLATFORM_ALIASES = {
    "x": "twitter",
    "x.com": "twitter",
    "twitter.com": "twitter",
    "github.com": "github",
    "patreonservice": "patreon",  # Gravatar's name for it.
}


PLATFORM_DISPLAY_NAMES = {"twitter": "X", "github": "GitHub"}


def normalize_platform(value: str) -> str:
    """Map platform aliases to stable names, retaining unknown instance names."""
    name = value.strip()
    if not name.isascii() or not _PLATFORM.fullmatch(name.lower()):
        raise InvalidIdentifierError(f"not a platform name: {value!r}")
    return _PLATFORM_ALIASES.get(name.lower(), name.lower())


# Append only (ADR-0037): another source's lowercased name → the name already shipped.
_BREACH_ALIASES: dict[str, str] = {}


def normalize_breach(value: str) -> str:
    """Normalize a Breach: the source's own name for it, lowercased, e.g. `doordash-2026`.

    Sources choose these names freely, so only blank names and names with line
    breaks or other control characters are rejected. A name in the alias table
    maps to the one vante already uses, so one breach keeps one key.
    """
    name = value.strip().lower()
    if not name or not name.isprintable():
        raise InvalidIdentifierError(f"not a breach name: {value!r}")
    return _BREACH_ALIASES.get(name, name)


def normalize_account(value: str) -> str:
    """Normalize an Account: `<platform>:<account ID>`, e.g. `github:12345`.

    The platform is lowercased and made of ASCII letters, digits, `.`, `_`
    and `-`, starting with a letter or digit; a federated platform is named by
    its instance (`mastodon.social`). The account ID is the platform's stable
    ID for the account, not its changeable handle, and it is kept exactly as
    given because some platforms' IDs are case-sensitive. It may contain `:`
    but no whitespace.
    """
    platform, colon, account_id = value.strip().partition(":")
    if (
        not colon
        or platform != platform.strip()
        or not account_id
        or any(char.isspace() or not char.isprintable() for char in account_id)
    ):
        raise InvalidIdentifierError(f"not a platform:account-ID pair: {value!r}")
    return f"{normalize_platform(platform)}:{account_id}"


def _format_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return f"::ffff:{address.ipv4_mapped}"
    return str(address)


def _normalize_label(label: str, value: str) -> str:
    try:
        if not label.isascii() or label.startswith("xn--"):
            label = idna.alabel(label).decode("ascii")
    except idna.IDNAError as error:
        raise InvalidIdentifierError(f"not a domain name: {value!r}: {error}") from error
    if not _DNS_LABEL.fullmatch(label):
        raise InvalidIdentifierError(f"not a domain name: {value!r}: bad label {label!r}")
    return label


def _is_ip_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


_NORMALIZERS: dict[EntityType, Callable[[str], str]] = {
    EntityType.USERNAME: normalize_username,
    EntityType.PLATFORM: normalize_platform,
    EntityType.BREACH: normalize_breach,
    EntityType.ACCOUNT: normalize_account,
    EntityType.EMAIL: normalize_email,
    EntityType.PHONE: normalize_phone,
    EntityType.DOMAIN: normalize_domain,
    EntityType.IP: normalize_ip,
    EntityType.NETBLOCK: normalize_netblock,
    EntityType.CERTIFICATE: normalize_certificate,
    EntityType.URL: normalize_url,
}

HARD_IDENTIFIER_TYPES: frozenset[EntityType] = frozenset(_NORMALIZERS)
"""Entity types whose value is a hard identifier, so they have a `normalized_key`."""


def normalized_key(entity_type: EntityType, value: str) -> str | None:
    """Return the `normalized_key` of a value of the given type.

    Hard-identifier types return their normalized value and raise
    `InvalidIdentifierError` for an invalid one. Soft types return `None`:
    they have no key, though they can carry registry identifiers.
    """
    normalize = _NORMALIZERS.get(entity_type)
    return None if normalize is None else normalize(value)
