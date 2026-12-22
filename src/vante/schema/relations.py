"""Relation types: a closed vocabulary with allowed (source type, target type) pairs.

Relations are directed: `source -[type]-> target` reads as a sentence, e.g.
`acme.com resolves_to 192.0.2.1` or `Jane Doe employed_by ACME Corp`. The
vocabulary is closed (ADR-0011, ADR-0017) because graph queries and exports
depend on it, and every relation type allows only the pairs listed on it.
"""

from enum import StrEnum
from itertools import product

from vante.schema.entities import HARD_IDENTIFIER_TYPES, EntityType

_E = EntityType


class RelationType(StrEnum):
    """A relation type, read as `source -[type]-> target`, with its allowed pairs.

    - `resolves_to`: the domain has an A or AAAA record for the IP. Domain → IP.
    - `mail_handled_by`: the target is one of the domain's MX hosts. Domain → Domain.
    - `name_server`: the target is one of the domain's NS hosts. Domain → Domain.
    - `alias_of`: the domain is a CNAME for the target. Domain → Domain.
    - `subdomain_of`: the source is a name anywhere under the target, not
      only one label below it, e.g. `api.dev.acme.com subdomain_of acme.com`.
      Ingest checks that the names nest. Domain → Domain.
    - `owns`: the source owns or controls the target. Person or Organization →
      Organization, Domain, Netblock, Email, Phone or Account; Organization →
      Organization is a parent and its subsidiary.
    - `registered`: the source is a domain's registrant (WHOIS/RDAP) or the
      identity an account was signed up with. Person, Organization, Email or
      Phone → Domain or Account.
    - `uses_alias`: the source goes by the handle. Person, Organization or
      Account → Username.
    - `employed_by`: the person works or worked for the organization. Person →
      Organization.
    - `exposed_in`: a source lists the address in the breach. It doesn't show
      that the owner had an account there (ADR-0037). Email → Breach.
    - `same_as`: both entities are the same thing. A soft type (Person,
      Organization, Location, Document) → the same type, and only inside a
      claim, never as a fact: confirming the claim is what merges the two
      entities (ADR-0008, ADR-0017). Hard-identifier entities are never merged
      by a claim: two Accounts run by one human stay two Accounts, and the claim
      is that one Person `owns` both.
    """

    RESOLVES_TO = "resolves_to"
    MAIL_HANDLED_BY = "mail_handled_by"
    NAME_SERVER = "name_server"
    ALIAS_OF = "alias_of"
    SUBDOMAIN_OF = "subdomain_of"
    OWNS = "owns"
    REGISTERED = "registered"
    USES_ALIAS = "uses_alias"
    EMPLOYED_BY = "employed_by"
    HAS_ACCOUNT_ON = "has_account_on"
    EXPOSED_IN = "exposed_in"
    IN_DOMAIN = "in_domain"
    COVERS = "covers"
    IN_NETBLOCK = "in_netblock"
    OFFICER_OF = "officer_of"
    SAME_AS = "same_as"


_OWNERS = (_E.PERSON, _E.ORGANIZATION)
_OWNED = (_E.ORGANIZATION, _E.DOMAIN, _E.NETBLOCK, _E.EMAIL, _E.PHONE, _E.ACCOUNT)
_REGISTRANTS = (_E.PERSON, _E.ORGANIZATION, _E.EMAIL, _E.PHONE)
_REGISTERED = (_E.DOMAIN, _E.ACCOUNT)
_ALIAS_USERS = (_E.PERSON, _E.ORGANIZATION, _E.ACCOUNT)

_FACT_PAIRS: dict[RelationType, frozenset[tuple[EntityType, EntityType]]] = {
    RelationType.HAS_ACCOUNT_ON: frozenset(
        product((_E.EMAIL, _E.PHONE, _E.USERNAME), (_E.PLATFORM,))
    ),
    RelationType.EXPOSED_IN: frozenset({(_E.EMAIL, _E.BREACH)}),
    RelationType.IN_DOMAIN: frozenset({(_E.EMAIL, _E.DOMAIN)}),
    RelationType.COVERS: frozenset({(_E.CERTIFICATE, _E.DOMAIN)}),
    RelationType.IN_NETBLOCK: frozenset({(_E.IP, _E.NETBLOCK)}),
    RelationType.OFFICER_OF: frozenset(product(_OWNERS, (_E.ORGANIZATION,))),
    RelationType.RESOLVES_TO: frozenset({(_E.DOMAIN, _E.IP)}),
    RelationType.MAIL_HANDLED_BY: frozenset({(_E.DOMAIN, _E.DOMAIN)}),
    RelationType.NAME_SERVER: frozenset({(_E.DOMAIN, _E.DOMAIN)}),
    RelationType.ALIAS_OF: frozenset({(_E.DOMAIN, _E.DOMAIN)}),
    RelationType.SUBDOMAIN_OF: frozenset({(_E.DOMAIN, _E.DOMAIN)}),
    RelationType.OWNS: frozenset(product(_OWNERS, _OWNED)),
    RelationType.REGISTERED: frozenset(product(_REGISTRANTS, _REGISTERED)),
    RelationType.USES_ALIAS: frozenset(product(_ALIAS_USERS, (_E.USERNAME,))),
    RelationType.EMPLOYED_BY: frozenset({(_E.PERSON, _E.ORGANIZATION)}),
}


def is_allowed_relation(
    relation: RelationType,
    source_type: EntityType,
    target_type: EntityType,
    *,
    in_claim: bool = False,
) -> bool:
    """Whether `source_type -[relation]-> target_type` is allowed.

    Pass `in_claim=True` for a relation a claim asserts. Every pair allowed
    as a fact is allowed in a claim too; `same_as` between two soft entities
    of the same type is allowed only in a claim.
    """
    if relation is RelationType.SAME_AS:
        return in_claim and source_type is target_type and source_type not in HARD_IDENTIFIER_TYPES
    return (source_type, target_type) in _FACT_PAIRS[relation]
