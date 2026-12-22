"""Entity types and the normalization of hard identifiers (ADR-0008, ADR-0017).

Each hard-identifier type has a pure function that turns a raw value into its
`normalized_key`. Two entities of the same type with the same key are the same
entity, so the store merges them automatically. The rules are deliberately
conservative: a missed merge can be fixed with a claim, a wrong merge silently
spreads through every later pivot.

Every function raises `InvalidIdentifierError` (a `ValueError`) for a value
that isn't a valid identifier of its type, so inside a Pydantic model it surfaces
as a validation error.
"""

import ipaddress
import re
import unicodedata
from collections.abc import Callable
from enum import StrEnum
from string import ascii_uppercase
from typing import Self
from urllib.parse import urlsplit

import idna
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    field_validator,
    model_validator,
)


class EntityType(StrEnum):
    """The core entity types (design §3), named after STIX 2.1 where it has a match.

    The value format of each type:

    - `person`: a human's name. Soft.
    - `organization`: a company, agency or group's name. Soft.
    - `username`: a bare handle without a platform, e.g. `jdoe`.
    - `platform`: the stable platform name, e.g. `twitter`.
    - `breach`: a breach by its source's own name for it, e.g. `Adobe`.
    - `account`: one platform's account as `<platform>:<account ID>`, e.g. `github:12345`.
    - `email`: an email address.
    - `phone`: a phone number in E.164 form, e.g. `+14155550123`.
    - `domain`: a DNS name, e.g. `acme.com`.
    - `ip`: an IPv4 or IPv6 address.
    - `netblock`: a CIDR block, e.g. `192.0.2.0/24`, or an ASN, e.g. `AS13335`.
    - `certificate`: an X.509 certificate's SHA-256 fingerprint in hex.
    - `url`: an absolute URL with a host.
    - `location`: a place, such as a postal address or a city. Soft.
    - `document`: a document or captured page, by its title or name. Soft.

    Every type but the soft ones is a hard identifier with a `normalized_key`.
    Soft entities can also match by registry identifier (ADR-0035).
    """

    PERSON = "person"
    ORGANIZATION = "organization"
    USERNAME = "username"
    PLATFORM = "platform"
    BREACH = "breach"
    ACCOUNT = "account"
    EMAIL = "email"
    PHONE = "phone"
    DOMAIN = "domain"
    IP = "ip"
    NETBLOCK = "netblock"
    CERTIFICATE = "certificate"
    URL = "url"
    LOCATION = "location"
    DOCUMENT = "document"


class InvalidIdentifierError(ValueError):
    """A value is not a valid hard identifier of the type it was given as."""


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


def _company_number(value: str) -> str:
    return value.zfill(8) if value.isdigit() else value.upper()


def _rir_org(value: str) -> str:
    rir, _, handle = value.partition(":")
    return f"{rir.lower()}:{handle.upper()}"


def _siren(value: str) -> str:
    siren = "".join(value.split())
    if siren == "000000000":  # A placeholder, though its check digit is right.
        raise InvalidIdentifierError(f"not a SIREN: {value!r}")
    # The last digit is a Luhn check digit: every second digit from the right counts double.
    doubled = (int(digit) * (1 + i % 2) for i, digit in enumerate(reversed(siren)))
    if sum(n - 9 if n > 9 else n for n in doubled) % 10:
        raise InvalidIdentifierError(f"not a SIREN, its check digit is wrong: {value!r}")
    return siren


def _fr_officer(value: str) -> str:
    siren, name, born = value.split(":")
    letters = unicodedata.normalize("NFKD", name)
    plain = "".join(char for char in letters if not unicodedata.combining(char))
    key = " ".join(plain.casefold().split())
    if not key or ":" in key:  # NFKD can turn another character into a colon.
        raise InvalidIdentifierError(f"not an officer's name: {value!r}")
    return f"{_siren(siren)}:{key}:{born}"


_GERMAN_REGISTERS: dict[str, str] = {
    name.lower(): name for name in ("HRA", "HRB", "GnR", "GsR", "PR", "VR")
}

# Register departments with a code of their own, mapped to their court's: four in
# Baden-Württemberg, and the association registers of nine Saarland courts. The other
# departments add a letter to the court's code, as in `F1103R`, which is dropped.
_GERMAN_COURT_ALIASES = {
    "B8534": "B2609",  # Stuttgart
    "B8535": "B1601",  # Mannheim
    "B8536": "B1204",  # Freiburg
    "B8537": "B2805",  # Ulm
    "V1120": "V1105",  # Neunkirchen
    "V1121": "V1110",  # Saarlouis
    "V1122": "V1102",  # Homburg
    "V1123": "V1111",  # St. Ingbert
    "V1124": "V1107",  # Ottweiler
    "V1125": "V1103",  # Lebach
    "V1126": "V1112",  # St. Wendel
    "V1127": "V1104",  # Merzig
    "V1128": "V1115",  # Völklingen
}

# These courts have one suffix, which sources often leave out: Berlin, Cottbus,
# Frankfurt (Oder), Neuruppin and Potsdam.
_GERMAN_COURT_SUFFIXES = {"F1103": "B", "G1103": "CB", "G1207": "FF", "G1309": "NP", "G1312": "P"}

# Bremen, Flensburg, Kiel, Lübeck and Pinneberg took over other courts' registers, and only a
# suffix tells the numbers apart, as in `18394 FL`.
_GERMAN_COURTS_NEEDING_A_SUFFIX = frozenset({"H1101", "X1112", "X1517", "X1721", "X1321"})

_BERLIN = "F1103"


def _de_register(value: str) -> str:
    register, court, number = value.split("-")
    court = court.upper()[:5]  # Without a register department's letter.
    court = _GERMAN_COURT_ALIASES.get(court, court)
    number = "".join(number.split()).upper().lstrip("0")
    digits = number.rstrip(ascii_uppercase)
    suffix = number.removeprefix(digits)
    register = _GERMAN_REGISTERS[register.lower()]
    # Berlin numbers its associations twice, as `B` and as `Nz`.
    berlin_association = court == _BERLIN and register == "VR"
    if court in _GERMAN_COURTS_NEEDING_A_SUFFIX or berlin_association:
        if not suffix:
            raise InvalidIdentifierError(f"this court's numbers need their suffix: {value!r}")
    elif suffix and suffix != _GERMAN_COURT_SUFFIXES.get(court):
        raise InvalidIdentifierError(f"not a suffix of this court: {value!r}")
    else:
        number = digits
    return f"{register}-{court}-{number}"


_SIREN = r"[0-9](?:\s*[0-9]){8}"

# Each scheme supplies the accepted value format and its canonical form (ADR-0035).
_REGISTRY_SCHEMES: dict[str, tuple[str, Callable[[str], str]]] = {
    "lei": (r"[a-zA-Z0-9]{18}[0-9]{2}", str.upper),
    "gb-coh": (r"[0-9]{1,8}|[a-zA-Z0-9]{8}", _company_number),
    "gb-coh-officer": (r"[a-zA-Z0-9_-]+", str),  # Opaque, case-sensitive ID.
    "rir-org": (r"[A-Za-z]+:[A-Za-z0-9_.-]+", _rir_org),
    "fr-siren": (_SIREN, _siren),
    "fr-officer": (rf"{_SIREN}:[^:]+:[0-9]{{4}}-(?:0[1-9]|1[0-2])", _fr_officer),
    "de-register": (
        rf"(?ai:{'|'.join(_GERMAN_REGISTERS)})-[A-Za-z][0-9]{{4}}[A-Za-z]?"
        r"-0*[1-9][0-9]*\s*[A-Za-z]{0,3}",
        _de_register,
    ),
}
REGISTRY_IDENTIFIER_PATTERN = rf"^({'|'.join(_REGISTRY_SCHEMES)}):.+$"


def normalize_registry_identifier(identifier: str) -> str:
    """Canonical scheme:value for a Person or Organization."""
    scheme, _, value = identifier.strip().partition(":")
    rule = _REGISTRY_SCHEMES.get(scheme)
    if rule is None or not re.fullmatch(rule[0], value):
        raise InvalidIdentifierError(f"invalid registry identifier: {identifier!r}")
    return f"{scheme}:{rule[1](value)}"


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


class Entity(BaseModel):
    """A typed entity value with optional attributes.

    `value` is kept exactly as the source gave it, for display. A
    hard-identifier value must be valid for its type, and its
    `normalized_key` is what the store merges on (ADR-0017).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: EntityType
    value: str = Field(
        min_length=1,
        description="The value as the source gave it, in the format its type describes.",
    )
    attributes: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Type-specific details the source reported, such as a display name.",
    )

    _normalized_key: str | None = PrivateAttr(default=None)

    @field_validator("value")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("an entity value must not be blank")
        return value

    @model_validator(mode="after")
    def _normalize(self) -> Self:
        self._normalized_key = normalized_key(self.type, self.value)
        return self

    @property
    def normalized_key(self) -> str | None:
        """The merge key of a hard identifier, or `None` for a soft type."""
        return self._normalized_key
