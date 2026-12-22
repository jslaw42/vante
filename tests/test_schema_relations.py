import pytest

from vante.schema import HARD_IDENTIFIER_TYPES, EntityType, RelationType, is_allowed_relation

E = EntityType
R = RelationType


def test_relation_types_are_a_closed_snake_case_vocabulary() -> None:
    assert {relation.value for relation in RelationType} == {
        "resolves_to",
        "mail_handled_by",
        "name_server",
        "alias_of",
        "subdomain_of",
        "owns",
        "registered",
        "uses_alias",
        "employed_by",
        "has_account_on",
        "exposed_in",
        "in_domain",
        "covers",
        "in_netblock",
        "officer_of",
        "same_as",
    }


@pytest.mark.parametrize(
    ("relation", "source", "target"),
    [
        (R.RESOLVES_TO, E.DOMAIN, E.IP),
        (R.MAIL_HANDLED_BY, E.DOMAIN, E.DOMAIN),
        (R.NAME_SERVER, E.DOMAIN, E.DOMAIN),
        (R.ALIAS_OF, E.DOMAIN, E.DOMAIN),
        (R.SUBDOMAIN_OF, E.DOMAIN, E.DOMAIN),
        (R.OWNS, E.PERSON, E.DOMAIN),
        (R.OWNS, E.ORGANIZATION, E.NETBLOCK),
        (R.OWNS, E.ORGANIZATION, E.ORGANIZATION),
        (R.OWNS, E.PERSON, E.ACCOUNT),
        (R.REGISTERED, E.EMAIL, E.DOMAIN),
        (R.REGISTERED, E.ORGANIZATION, E.DOMAIN),
        (R.REGISTERED, E.EMAIL, E.ACCOUNT),
        (R.USES_ALIAS, E.PERSON, E.USERNAME),
        (R.USES_ALIAS, E.ACCOUNT, E.USERNAME),
        (R.HAS_ACCOUNT_ON, E.EMAIL, E.PLATFORM),
        (R.HAS_ACCOUNT_ON, E.PHONE, E.PLATFORM),
        (R.HAS_ACCOUNT_ON, E.USERNAME, E.PLATFORM),
        (R.EXPOSED_IN, E.EMAIL, E.BREACH),
        (R.IN_DOMAIN, E.EMAIL, E.DOMAIN),
        (R.COVERS, E.CERTIFICATE, E.DOMAIN),
        (R.IN_NETBLOCK, E.IP, E.NETBLOCK),
        (R.OFFICER_OF, E.PERSON, E.ORGANIZATION),
        (R.OFFICER_OF, E.ORGANIZATION, E.ORGANIZATION),
        (R.EMPLOYED_BY, E.PERSON, E.ORGANIZATION),
    ],
)
def test_allowed_pairs_are_facts(
    relation: RelationType, source: EntityType, target: EntityType
) -> None:
    assert is_allowed_relation(relation, source, target)
    assert is_allowed_relation(relation, source, target, in_claim=True)


@pytest.mark.parametrize(
    ("relation", "source", "target"),
    [
        (R.RESOLVES_TO, E.IP, E.DOMAIN),  # direction matters
        (R.RESOLVES_TO, E.DOMAIN, E.DOMAIN),
        (R.ALIAS_OF, E.USERNAME, E.USERNAME),
        (R.SUBDOMAIN_OF, E.DOMAIN, E.IP),
        (R.SUBDOMAIN_OF, E.URL, E.DOMAIN),
        (R.SUBDOMAIN_OF, E.DOMAIN, E.URL),
        (R.EMPLOYED_BY, E.ORGANIZATION, E.PERSON),
        (R.EMPLOYED_BY, E.PERSON, E.PERSON),
        (R.OWNS, E.DOMAIN, E.PERSON),
        (R.REGISTERED, E.DOMAIN, E.EMAIL),
        (R.USES_ALIAS, E.USERNAME, E.PERSON),
    ],
)
def test_other_pairs_are_not_allowed(
    relation: RelationType, source: EntityType, target: EntityType
) -> None:
    assert not is_allowed_relation(relation, source, target)
    assert not is_allowed_relation(relation, source, target, in_claim=True)


@pytest.mark.parametrize("entity_type", [E.PERSON, E.ORGANIZATION, E.LOCATION, E.DOCUMENT])
def test_same_as_links_two_soft_entities_of_one_type_only_inside_a_claim(
    entity_type: EntityType,
) -> None:
    assert is_allowed_relation(R.SAME_AS, entity_type, entity_type, in_claim=True)
    assert not is_allowed_relation(R.SAME_AS, entity_type, entity_type)


@pytest.mark.parametrize("entity_type", sorted(HARD_IDENTIFIER_TYPES))
def test_same_as_never_links_hard_identifier_entities(entity_type: EntityType) -> None:
    # Two Accounts run by one human stay two Accounts; that claim is Person owns Account.
    assert not is_allowed_relation(R.SAME_AS, entity_type, entity_type, in_claim=True)


def test_same_as_never_links_different_types() -> None:
    assert not is_allowed_relation(R.SAME_AS, E.PERSON, E.ORGANIZATION, in_claim=True)


_OWNERS = ("person", "organization")
_OWNED = ("organization", "domain", "netblock", "email", "phone", "account")
_REGISTRANTS = ("person", "organization", "email", "phone")

# The agreed fact pairs, written out independently of the implementation.
EXPECTED_FACT_PAIRS: dict[str, set[tuple[str, str]]] = {
    "resolves_to": {("domain", "ip")},
    "mail_handled_by": {("domain", "domain")},
    "name_server": {("domain", "domain")},
    "alias_of": {("domain", "domain")},
    "subdomain_of": {("domain", "domain")},
    "owns": {(source, target) for source in _OWNERS for target in _OWNED},
    "registered": {(source, target) for source in _REGISTRANTS for target in ("domain", "account")},
    "uses_alias": {("person", "username"), ("organization", "username"), ("account", "username")},
    "employed_by": {("person", "organization")},
    "has_account_on": {(s, "platform") for s in ("email", "phone", "username")},
    "exposed_in": {("email", "breach")},
    "in_domain": {("email", "domain")},
    "covers": {("certificate", "domain")},
    "in_netblock": {("ip", "netblock")},
    "officer_of": {("person", "organization"), ("organization", "organization")},
    "same_as": set(),
}


@pytest.mark.parametrize("relation", list(RelationType))
def test_fact_pairs_are_exactly_the_agreed_ones(relation: RelationType) -> None:
    allowed = {
        (source.value, target.value)
        for source in EntityType
        for target in EntityType
        if is_allowed_relation(relation, source, target)
    }

    assert allowed == EXPECTED_FACT_PAIRS[relation.value]
