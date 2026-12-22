"""Where everything given to the store is redacted, before a domain module sees it (ADR-0014).

`Transaction` passes each text it is given through here and hands on only the result, so the
domain modules never redact. Text that identifies something is refused instead, since a
placeholder can't stand in for it.
"""

from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import overload

from pydantic import JsonValue, ValidationError

from vante.redaction import Redactor
from vante.schema import Entity
from vante.store.models import AdapterRun, AnalystInput, EvidenceRecord, Relation, StoreError


class WriteRedaction:
    """Makes the arguments of one transaction's writes safe to store."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor

    @overload
    def text(self, text: str) -> str: ...
    @overload
    def text(self, text: str | None) -> str | None: ...
    def text(self, text: str | None) -> str | None:
        return None if text is None else self._redactor.redact_text(text)

    @overload
    def attributes(self, attributes: Mapping[str, JsonValue]) -> dict[str, JsonValue]: ...
    @overload
    def attributes(
        self, attributes: Mapping[str, JsonValue] | None
    ) -> dict[str, JsonValue] | None: ...
    def attributes(self, attributes: Mapping[str, JsonValue] | None) -> dict[str, JsonValue] | None:
        return None if attributes is None else self._redactor.redact_attributes(attributes)

    def names(self, names: Collection[str] | None) -> frozenset[str] | None:
        """Attribute names, redacted as they are where they are the keys of attributes."""
        return None if names is None else frozenset(map(self._redactor.redact_text, names))

    def refuse_secret(self, what: str, *identifiers: str | None) -> None:
        """Refuse text that is only ever matched as a whole if it holds a secret."""
        if any(i is not None and self._redactor.redact_text(i) != i for i in identifiers):
            raise StoreError(f"{what} contains a configured secret")

    def entity(self, entity: Entity) -> Entity:
        """The entity with its normalized key derived from the redacted value, never from a
        transformed secret."""
        value = self.text(entity.value)
        attributes = self.attributes(entity.attributes)
        try:
            safe = Entity(type=entity.type, value=value, attributes=attributes)
        except ValidationError:
            raise StoreError(
                f"cannot redact a configured secret in a {entity.type} identifier"
            ) from None
        # Normalizing can also turn text that didn't match a secret into one that does.
        self.refuse_secret("normalized identifier", safe.normalized_key)
        return safe

    def relation(self, relation: Relation) -> Relation:
        return replace(relation, attributes=self.attributes(relation.attributes))

    def assertion(self, asserts: Entity | Relation) -> Entity | Relation:
        return self.entity(asserts) if isinstance(asserts, Entity) else self.relation(asserts)

    def evidence(self, record: EvidenceRecord) -> EvidenceRecord:
        """The record with its text redacted, except what must name something already stored:
        the investigation and the artifacts' hashes."""
        match record:
            case AnalystInput():
                return replace(record, description=self.text(record.description))
            case AdapterRun():
                return replace(
                    record,
                    adapter=self.text(record.adapter),
                    adapter_version=self.text(record.adapter_version),
                    contract_version=self.text(record.contract_version),
                    image_digest=self.text(record.image_digest),
                    command=self.text(record.command),
                    egress=self.text(record.egress),
                    endpoint=self.text(record.endpoint),
                    artifacts=tuple(
                        replace(a, media_type=self.text(a.media_type)) for a in record.artifacts
                    ),
                )
