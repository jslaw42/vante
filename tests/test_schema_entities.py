import pytest
from pydantic import ValidationError

from vante.schema import (
    HARD_IDENTIFIER_TYPES,
    Entity,
    EntityType,
    InvalidIdentifierError,
    normalized_key,
)
from vante.schema.entities import _hard_identifiers


def test_there_are_fifteen_core_entity_types_with_snake_case_values() -> None:
    assert {entity_type.value for entity_type in EntityType} == {
        "person",
        "organization",
        "username",
        "account",
        "platform",
        "breach",
        "email",
        "phone",
        "domain",
        "ip",
        "netblock",
        "certificate",
        "url",
        "location",
        "document",
    }


def test_soft_types_are_exactly_person_organization_location_and_document() -> None:
    assert set(EntityType) - HARD_IDENTIFIER_TYPES == {
        EntityType.PERSON,
        EntityType.ORGANIZATION,
        EntityType.LOCATION,
        EntityType.DOCUMENT,
    }


@pytest.mark.parametrize(
    ("entity_type", "value", "key"),
    [
        (EntityType.EMAIL, "Jane@ACME.com", "jane@acme.com"),
        (EntityType.DOMAIN, "ACME.com.", "acme.com"),
        (EntityType.IP, "2001:DB8::1", "2001:db8::1"),
        (EntityType.NETBLOCK, "as13335", "AS13335"),
        (EntityType.CERTIFICATE, "AB" * 32, "ab" * 32),
        (EntityType.URL, "HTTPS://ACME.com", "https://acme.com/"),
        (EntityType.PHONE, "+1 415 555 0123", "+14155550123"),
        (EntityType.USERNAME, "@JDoe", "jdoe"),
        (EntityType.ACCOUNT, "GitHub:12345", "github:12345"),
        (EntityType.BREACH, " DoorDash-2026 ", "doordash-2026"),
        (EntityType.BREACH, "Exploit.In & Friends #1", "exploit.in & friends #1"),
    ],
)
def test_hard_identifier_types_get_a_normalized_key(
    entity_type: EntityType, value: str, key: str
) -> None:
    assert normalized_key(entity_type, value) == key


@pytest.mark.parametrize(
    "entity_type",
    [EntityType.PERSON, EntityType.ORGANIZATION, EntityType.LOCATION, EntityType.DOCUMENT],
)
def test_soft_types_have_no_normalized_key(entity_type: EntityType) -> None:
    assert normalized_key(entity_type, "Jane Doe") is None


def test_normalized_key_rejects_an_invalid_hard_identifier() -> None:
    with pytest.raises(InvalidIdentifierError):
        normalized_key(EntityType.EMAIL, "not-an-email")


def test_entity_keeps_its_value_as_given_and_exposes_the_normalized_key() -> None:
    entity = Entity(type=EntityType.EMAIL, value="Jane.Doe@ACME.com")

    assert entity.value == "Jane.Doe@ACME.com"
    assert entity.normalized_key == "jane.doe@acme.com"


def test_soft_entity_has_no_normalized_key() -> None:
    entity = Entity(type=EntityType.PERSON, value="Jane Doe", attributes={"born": 1980})

    assert entity.normalized_key is None
    assert entity.attributes == {"born": 1980}


def test_entity_with_an_invalid_hard_identifier_is_a_validation_error() -> None:
    with pytest.raises(ValidationError, match="not an IP address"):
        Entity.model_validate({"type": "ip", "value": "999.0.0.1"})


@pytest.mark.parametrize("value", ["", "   "])
def test_entity_value_must_not_be_blank(value: str) -> None:
    with pytest.raises(ValidationError):
        Entity(type=EntityType.PERSON, value=value)


def test_entity_rejects_unknown_types_and_fields() -> None:
    with pytest.raises(ValidationError):
        Entity.model_validate({"type": "vehicle", "value": "ABC-123"})
    with pytest.raises(ValidationError):
        Entity.model_validate({"type": "person", "value": "Jane", "normalized_key": "jane"})


def test_platforms_and_accounts_share_stable_names() -> None:
    for name in ("Twitter", "X", "twitter.com", "x.com"):
        assert normalized_key(EntityType.PLATFORM, name) == "twitter"
        assert normalized_key(EntityType.ACCOUNT, f"{name}:Ab:3") == "twitter:Ab:3"
    assert normalized_key(EntityType.PLATFORM, " New.Service ") == "new.service"


def test_a_breach_alias_maps_another_sources_name_to_the_shipped_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No second breach source exists yet, so the shipped table has no rows to use here.
    monkeypatch.setitem(_hard_identifiers._BREACH_ALIASES, "adobe systems", "adobe")

    assert normalized_key(EntityType.BREACH, "Adobe Systems") == "adobe"


@pytest.mark.parametrize("value", ["", "  ", "ado\nbe", "ado\x00be"])
def test_a_breach_name_must_be_one_printable_line(value: str) -> None:
    with pytest.raises(InvalidIdentifierError, match="not a breach name"):
        normalized_key(EntityType.BREACH, value)
