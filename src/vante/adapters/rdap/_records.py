"""The contract records of one run, built from the servers' answers."""

import ipaddress
from contextlib import suppress
from itertools import count

from pydantic import JsonValue

from vante.adapters.rdap._answers import (
    AnswerEntity,
    DomainAnswer,
    Network,
    NetworkAnswer,
    is_placeholder,
    registration_attributes,
)
from vante.schema import (
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    InvalidIdentifierError,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
    normalize_email,
    normalize_phone,
    normalized_key,
)
from vante.schema.entities import normalize_registry_identifier

type Endpoint = IdEndpoint | RefEndpoint


def hard_key(entity_type: EntityType, value: str) -> str:
    """The normalized key of a hard identifier; raises `ValueError` for an invalid one."""
    key = normalized_key(entity_type, value)
    if key is None:
        raise ValueError(f"{entity_type} has no normalized key")
    return key


def _phone(value: JsonValue) -> str | None:
    """A vCard `tel` value as E.164: `tel:+44.2079460000;ext=12` is `+442079460000`."""
    if not isinstance(value, str):
        return None
    number = value.strip().removeprefix("tel:").partition(";")[0]
    try:
        return normalize_phone(number)
    except InvalidIdentifierError:
        return None


def _is_fax(parameters: dict[str, JsonValue]) -> bool:
    types = parameters.get("type")
    names = {types} if isinstance(types, str) else types if isinstance(types, list) else []
    lowered = {name.lower() for name in names if isinstance(name, str)}
    return "fax" in lowered and "voice" not in lowered


def _registrant_names(entity: AnswerEntity, redacted: set[str]) -> tuple[str | None, str | None]:
    """The registrant's unredacted personal name and organization. A vCard that describes an
    organization has no personal name, nor has one that repeats the organization as its name."""
    name = None if "fn" in redacted else entity.text("fn")
    organization = None if "org" in redacted else entity.text("org")
    if (entity.text("kind") or "").lower() == "org":
        return None, organization or name
    return (None if name == organization else name), organization


class Batch:
    """The entity and relation records of one run, shared across subjects.

    Inputs are relation endpoints by vante ID; an input domain also gets an entity record to
    carry its registration attributes, which ingest merges into it. Hard-identifier entities
    get one record per normalized key, and holders one per registry identifier. Refs are
    `<type>-1` onwards.
    """

    def __init__(self, input_ids: dict[tuple[EntityType, str], VanteId]) -> None:
        self.endpoints: dict[str, str] = {}
        self._input_ids = input_ids
        self._entities: dict[tuple[EntityType, str], EntityRecord] = {}
        self._relations: dict[tuple[RelationType, Endpoint, Endpoint], RelationRecord] = {}
        self._refs = count(1)

    def records(self) -> list[ContractRecord]:
        return [*self._entities.values(), *self._relations.values()]

    def add_domain(self, subject: VanteId, domain: str, answer: DomainAnswer) -> None:
        """Record what a domain's answer says: registration, name servers and registrant."""
        attributes: dict[str, JsonValue] = {}
        for registrar in answer.with_role("registrar")[:1]:
            name = registrar.text("fn")
            if name is not None:
                attributes["registrar"] = name
            for public_id in registrar.public_ids:
                if public_id.type.lower() == "iana registrar id":
                    attributes["registrar_iana_id"] = public_id.identifier
        attributes.update(registration_attributes(answer.status, answer.events))
        self._hard(EntityType.DOMAIN, domain, attributes)
        source = IdEndpoint(id=subject)
        for nameserver in answer.nameservers:
            if nameserver.ldh_name is None:
                continue
            with suppress(InvalidIdentifierError):
                target = self._hard(EntityType.DOMAIN, nameserver.ldh_name)
                self._relate(RelationType.NAME_SERVER, source, target)
        redacted = answer.redacted_fields()
        for registrant in answer.with_role("registrant"):
            for endpoint in self._registrant(registrant, redacted):
                self._relate(RelationType.REGISTERED, endpoint, source)

    def add_network(
        self,
        subject: VanteId,
        address: str,
        answer: NetworkAnswer,
        cidrs: list[Network],
        rir: str | None,
    ) -> None:
        """Record an IP's allocation: its CIDRs, the one the address is in, and its holder."""
        ip = ipaddress.ip_address(address)
        if not any(ip in cidr for cidr in cidrs):
            raise ValueError("the allocation does not contain the input IP")
        attributes = answer.attributes()
        netblocks: list[Endpoint] = []
        for cidr in cidrs:
            netblock = self._hard(EntityType.NETBLOCK, str(cidr), attributes)
            netblocks.append(netblock)
            if ip in cidr:
                self._relate(RelationType.IN_NETBLOCK, IdEndpoint(id=subject), netblock)
        for holder in answer.entities:
            if "registrant" not in holder.roles:
                continue
            owner = self._holder(holder, rir)
            if owner is not None:
                for netblock in netblocks:
                    self._relate(RelationType.OWNS, owner, netblock)

    def _registrant(self, entity: AnswerEntity, redacted: set[str]) -> list[Endpoint]:
        """The registrant's unredacted name, organization, emails and phones as entities."""
        name, organization = _registrant_names(entity, redacted)
        endpoints: list[Endpoint] = []
        if name is not None:
            endpoints.append(self._soft(EntityType.PERSON, name))
        if organization is not None:
            endpoints.append(self._soft(EntityType.ORGANIZATION, organization))
        if "email" not in redacted:
            endpoints += self._emails(entity)
        if "tel" not in redacted:
            endpoints += self._phones(entity)
        return endpoints

    def _emails(self, entity: AnswerEntity) -> list[Endpoint]:
        endpoints: list[Endpoint] = []
        for _, value in entity.properties("email"):
            if isinstance(value, str) and not is_placeholder(value):
                with suppress(InvalidIdentifierError):
                    endpoints.append(self._hard(EntityType.EMAIL, normalize_email(value)))
        return endpoints

    def _phones(self, entity: AnswerEntity) -> list[Endpoint]:
        """The entity's phone numbers that can be written as E.164, without fax numbers."""
        endpoints: list[Endpoint] = []
        for parameters, value in entity.properties("tel"):
            number = None if _is_fax(parameters) else _phone(value)
            if number is not None:
                endpoints.append(self._hard(EntityType.PHONE, number))
        return endpoints

    def _holder(self, entity: AnswerEntity, rir: str | None) -> Endpoint | None:
        """An allocation's holder as an Organization with its `rir-org` identifier, if it
        has a name; holders with one identifier share one record."""
        name = entity.text("fn") or entity.text("org")
        if name is None:
            return None
        identifier = None
        if rir is not None and entity.handle is not None:
            with suppress(InvalidIdentifierError):
                identifier = normalize_registry_identifier(f"rir-org:{rir}:{entity.handle}")
        if identifier is None:
            return self._soft(EntityType.ORGANIZATION, name)
        key = (EntityType.ORGANIZATION, identifier)
        record = self._entities.get(key)
        if record is None:
            record = self._entities[key] = EntityRecord(
                ref=self._ref(EntityType.ORGANIZATION),
                type=EntityType.ORGANIZATION,
                value=name,
                identifiers=(identifier,),
            )
        return RefEndpoint(ref=record.ref)

    def _hard(
        self, entity_type: EntityType, value: str, attributes: dict[str, JsonValue] | None = None
    ) -> Endpoint:
        """The endpoint for a hard identifier: its input's ID, or one record per key, which
        `attributes` are added to. An input gets a record only to carry attributes."""
        key = hard_key(entity_type, value)
        input_id = self._input_ids.get((entity_type, key))
        record = self._entities.get((entity_type, key))
        if record is None and (input_id is None or bool(attributes)):
            record = self._entities[(entity_type, key)] = EntityRecord(
                ref=self._ref(entity_type), type=entity_type, value=key
            )
        if record is not None and attributes is not None:
            record.attributes.update(attributes)
        if record is None or input_id is not None:
            return IdEndpoint(id=input_id)
        return RefEndpoint(ref=record.ref)

    def _soft(self, entity_type: EntityType, name: str) -> RefEndpoint:
        """A new record for a Person or Organization known only by name: names are shared, so
        two registrants with one name stay two entities."""
        ref = self._ref(entity_type)
        self._entities[(entity_type, f"#{ref}")] = EntityRecord(
            ref=ref, type=entity_type, value=name
        )
        return RefEndpoint(ref=ref)

    def _ref(self, entity_type: EntityType) -> str:
        return f"{entity_type.value}-{next(self._refs)}"

    def _relate(self, relation_type: RelationType, source: Endpoint, target: Endpoint) -> None:
        key = (relation_type, source, target)
        if key not in self._relations:
            self._relations[key] = RelationRecord(type=relation_type, source=source, target=target)
