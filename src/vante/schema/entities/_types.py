"""The entity types and the error for a value that isn't of its type."""

from enum import StrEnum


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
