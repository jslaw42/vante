"""No configured secret reaches the store, whichever text field carries it (ADR-0014).

The text fields come from the signatures of the `Transaction`'s write operations and the record
types they take, so a new operation, parameter or record field is tested without being listed
here. A new operation or record type only needs a valid sample, and fails until it has one.
"""

import inspect
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import NoneType, UnionType
from typing import Any, Literal, TypeAliasType, Union, get_args, get_origin, get_type_hints

import pytest
from pydantic import BaseModel, JsonValue

from vante.redaction import Redactor
from vante.schema import (
    Entity,
    EntityRecord,
    EntityType,
    RelationType,
    Scope,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import (
    Actor,
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    LeadState,
    LeadTransition,
    MergePreview,
    NewClaim,
    NewLead,
    ProposalOutcome,
    Relation,
    Store,
    StoreError,
    TokenUsage,
    Transaction,
    UnknownIdError,
)

SECRET = "SkLive0123456789AbCdEf"  # noqa: S105 -- a fake key
PLACEHOLDER = "[REDACTED:keys.demo]"
CASE = "case"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 12, 17, 13, 0, tzinfo=UTC)

READS = {"lead_subjects_of_specialist", "new_entities_of_lead"}
"""Public methods of `Transaction` itself that write nothing."""

OPERATIONS = sorted(
    name
    for name, member in vars(Transaction).items()
    if inspect.isfunction(member) and not name.startswith("_") and name not in READS
)

type Step = str | type
"""One step to a text field: a parameter or field name, the record type a value has there, or
one of the markers below."""
type Route = tuple[Step, ...]

ITEM = "[item]"
KEY = "[key]"
VALUE = "[value]"
NESTED = "[nested]"

NOT_TEXT = (Enum, VanteId, datetime, bool, int, float, NoneType)
READ_BACK = (MergePreview,)
"""Refused unless it equals what is stored, so it brings no new text."""


def text_fields(annotation: Any) -> Iterator[Route]:
    """The path to each place in a value of this type that can hold free text."""
    if annotation is JsonValue:  # recursive, so following its definition wouldn't end
        yield from ((), (NESTED,))
        return
    if isinstance(annotation, TypeAliasType):
        annotation = annotation.__value__
    origin = get_origin(annotation)
    if annotation is str:
        yield ()
    elif origin in (Union, UnionType):
        for member in get_args(annotation):
            yield from text_fields(member)
    elif origin is Literal:
        return
    elif isinstance(origin, type):
        yield from container_fields(annotation, origin)
    elif isinstance(annotation, type):
        yield from class_fields(annotation)
    else:
        raise untaught(annotation)


def container_fields(annotation: Any, container: type) -> Iterator[Route]:
    """`text_fields` of a mapping or collection type, such as `Sequence[str]`."""
    args = get_args(annotation)
    if issubclass(container, Mapping):
        yield (KEY,)
        yield from ((VALUE, *path) for path in text_fields(args[1]))
    elif issubclass(container, Collection):
        yield from ((ITEM, *path) for path in text_fields(args[0]))
    else:
        raise untaught(annotation)


def class_fields(annotation: type) -> Iterator[Route]:
    """`text_fields` of a record type, or none for a class whose values hold no new text."""
    if issubclass(annotation, (*NOT_TEXT, *READ_BACK)):
        return
    if not is_dataclass(annotation) and not issubclass(annotation, BaseModel):
        raise untaught(annotation)
    hints = get_type_hints(annotation)
    for name in field_names(annotation):
        yield from ((annotation, name, *path) for path in text_fields(hints[name]))


def untaught(annotation: Any) -> TypeError:
    return TypeError(f"teach this test what text {annotation!r} can hold")


def field_names(record: type) -> list[str]:
    if issubclass(record, BaseModel):
        return list(record.model_fields)
    assert is_dataclass(record)
    return [field.name for field in fields(record)]


def operation_fields() -> list[Any]:
    found = []
    for operation in OPERATIONS:
        hints = get_type_hints(getattr(Transaction, operation))
        del hints["return"]
        for parameter, annotation in hints.items():
            for path in text_fields(annotation):
                steps = [s.__name__ if isinstance(s, type) else s for s in (parameter, *path)]
                name = f"{operation}-{'.'.join(steps)}"
                found.append(pytest.param(operation, (parameter, *path), id=name))
    return found


@dataclass(frozen=True)
class Stored:
    """What the store holds before each operation, for the samples to refer to."""

    analyst: VanteId
    run: VanteId
    artifact: str
    person: VanteId
    company: VanteId
    claim: VanteId
    lead: VanteId
    running_lead: VanteId
    done_lead: VanteId


def samples(stored: Stored) -> dict[type, Any]:
    """One valid value of each record type an operation takes."""
    return {
        # Soft types and a URL, whose values stay valid with a placeholder in them.
        Entity: Entity(type=EntityType.PERSON, value="Ann", attributes={"born": "1990"}),
        EntityRecord: EntityRecord(ref="x", type=EntityType.ORGANIZATION, value="Acme"),
        Relation: Relation(RelationType.EMPLOYED_BY, stored.person, stored.company),
        AnalystInput: AnalystInput(CASE, "typed"),
        ArtifactRef: ArtifactRef(stored.artifact, "text/plain"),
        SubjectOutcomeRecord: SubjectOutcomeRecord(subject=stored.person, status="failed"),
        AdapterRun: AdapterRun(
            investigation=CASE,
            adapter="dns",
            adapter_version="1",
            contract_version="1.0",
            image_digest="sha256:abc",
            command="dns example.com",
            started_at=NOW,
            ended_at=NOW,
            egress="direct",
            endpoint="https://dns.example",
            exit_status=0,
        ),
        NewClaim: NewClaim(
            Entity(type=EntityType.PERSON, value="Ann", attributes={"born": "1990"}),
            confidence=0.5,
            rationale="looks right",
            evidence=[stored.analyst],
        ),
        NewLead: NewLead("infra", [stored.person], "worth a look", Actor.ANALYST),
        LeadTransition: LeadTransition(LeadState.APPROVED, Actor.ANALYST),
        TokenUsage: TokenUsage(role="lead", model="m", input_tokens=1, output_tokens=1),
    }


def calls(stored: Stored) -> dict[str, dict[str, Any]]:
    """Valid arguments for each write operation."""
    sample = samples(stored)
    claim: dict[str, Any] = {"claim": sample[NewClaim], "investigation": CASE}
    return {
        "add_investigation": {"name": "new"},
        "set_brief": {"investigation": CASE, "brief": "so far"},
        "add_seed": {"investigation": CASE, "entity": stored.person},
        "seed": {"investigation": CASE, "seed": sample[Entity], "description": "typed"},
        "record_evidence": {"record": sample[AnalystInput]},
        "record_analyst_message": {"investigation": CASE, "key": "m1", "text": "hello"},
        "upsert_entity": {"entity": sample[Entity], "evidence": stored.run},
        "upsert_registry_entity": {"record": sample[EntityRecord], "evidence": stored.run},
        "upsert_relation": {"relation": sample[Relation], "evidence": stored.run},
        "propose_claim": claim,
        "propose_claim_with_outcome": claim,
        "take_claim_notices": {"lead": stored.lead},
        "confirm_claim": {"claim": stored.claim, "investigation": CASE},
        "reject_claim": {"claim": stored.claim, "investigation": CASE},
        "create_lead": {"investigation": CASE, "lead": sample[NewLead]},
        "add_lead_run": {"lead": stored.lead, "evidence": stored.run},
        "transition_lead": {"lead": stored.lead, "transition": sample[LeadTransition]},
        "hold_lead": {"lead": stored.lead, "scope": Scope.ACTIVE, "reason": "wider"},
        "mark_lead_reported": {"lead": stored.done_lead},
        "append_audit": {"actor": Actor.SYSTEM, "action": "noted"},
        "record_usage": {"investigation": CASE, "usage": sample[TokenUsage]},
    }


def alongside(stored: Stored) -> dict[tuple[str, Route], dict[str, Any]]:
    """What else a call needs before one of its text fields may be given at all."""
    done = LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary="nothing")
    failed = LeadTransition(LeadState.FAILED, Actor.SYSTEM, error="timed out")
    return {
        ("transition_lead", ("transition", LeadTransition, "result_summary")): {
            "lead": stored.running_lead,
            "transition": done,
        },
        ("transition_lead", ("transition", LeadTransition, "error")): {
            "lead": stored.running_lead,
            "transition": failed,
        },
    }


def with_secret(value: Any, path: Route, sample: Mapping[type, Any]) -> Any:
    """`value` with the secret at `path`, filling in what it leaves out on the way there."""
    if not path:
        return SECRET
    step, rest = path[0], path[1:]
    if step == NESTED:
        return {SECRET: [{"deep": f"a {SECRET}"}]}
    if step == KEY:
        return {SECRET: "x"}
    if step == VALUE:
        return {"name": with_secret(None, rest, sample)}
    if step == ITEM:
        return (with_secret(None, rest, sample),)
    assert isinstance(step, type), f"{step} is not a record type"
    record = value if type(value) is step else sample[step]
    name = rest[0]
    assert isinstance(name, str)
    if (step, name) == (EntityRecord, "identifiers"):
        changed: Any = (f"gb-coh-officer:{SECRET}",)  # the contract refuses any other format
    else:
        changed = with_secret(getattr(record, name), rest[1:], sample)
    if isinstance(record, BaseModel):
        return type(record).model_validate({**dict(record), name: changed})
    return replace(record, **{name: changed})


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    redactor = Redactor({"keys.demo": SECRET})
    async with await Store.open(tmp_path, redactor=redactor) as store:
        yield store


@pytest.fixture
async def stored(store: Store) -> Stored:
    artifact = await store.put_artifact(b"captured")
    async with store.write() as tx:
        await tx.add_investigation(CASE)
        analyst = await tx.record_evidence(AnalystInput(CASE, "typed"))
        person, company = [
            (await tx.upsert_entity(Entity(type=entity_type, value=name), evidence=analyst)).id
            for entity_type, name in (
                (EntityType.PERSON, "Jane"),
                (EntityType.ORGANIZATION, "Acme"),
            )
        ]
        claim = await tx.propose_claim(
            NewClaim(
                Entity(type=EntityType.PERSON, value="Joe"),
                confidence=0.5,
                rationale="looks right",
                evidence=[analyst],
            ),
            investigation=CASE,
        )
        leads = [
            (
                await tx.create_lead(
                    CASE, NewLead("infra", [person], "worth a look", Actor.ANALYST)
                )
            ).id
            for _ in range(3)
        ]
        for lead in leads[1:]:
            for state in (LeadState.APPROVED, LeadState.RUNNING):
                await tx.transition_lead(lead, LeadTransition(state, Actor.ANALYST))
        await tx.transition_lead(
            leads[2], LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary="nothing")
        )
        found = Stored(analyst, analyst, artifact, person, company, claim.id, *leads)
        run = await tx.record_evidence(samples(found)[AdapterRun])
    return replace(found, run=run)


def dump(project: Path) -> str:
    """Every row of the database, as text."""
    with closing(sqlite3.connect(project / "vante.db")) as conn:
        return "\n".join(conn.iterdump())


LOOKED_UP = "investigation"
"""The parameters and fields of this name look up a stored name, and store nothing."""

REFUSED = {
    ("add_investigation", ("name",)): StoreError,
    ("record_analyst_message", ("key",)): StoreError,
    ("propose_claim", ("proposal_key",)): StoreError,
    ("propose_claim_with_outcome", ("proposal_key",)): StoreError,
    ("upsert_registry_entity", ("record", EntityRecord, "identifiers", ITEM)): StoreError,
    (
        "record_evidence",
        ("record", AdapterRun, "artifacts", ITEM, ArtifactRef, "sha256"),
    ): ValueError,
}
"""Identifiers, which a placeholder can't stand in for."""

NOT_KEPT = {("upsert_registry_entity", ("record", EntityRecord, "ref"))}
"""A ref only means something within its adapter run, so the store ignores it."""


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_the_sample_calls_succeed(store: Store, stored: Stored, operation: str) -> None:
    """Otherwise a refusal could hide that the secret would have been stored."""
    async with store.write() as tx:
        await getattr(tx, operation)(**calls(stored)[operation])


@pytest.mark.parametrize(("operation", "path"), operation_fields())
async def test_a_secret_in_any_text_field_is_not_stored(
    store: Store, stored: Stored, tmp_path: Path, operation: str, path: Route
) -> None:
    parameter, *rest = path
    assert isinstance(parameter, str)
    arguments = calls(stored)[operation] | alongside(stored).get((operation, path), {})
    arguments[parameter] = with_secret(arguments.get(parameter), tuple(rest), samples(stored))

    async def write() -> object:
        async with store.write() as tx:
            return await getattr(tx, operation)(**arguments)

    refusal = UnknownIdError if path[-1] == LOOKED_UP else REFUSED.get((operation, path))
    if refusal is None:
        shown = repr(await write())
    else:
        with pytest.raises(refusal) as refused:
            await write()
        # The others name what wasn't found; whoever shows an error redacts it.
        shown = str(refused.value) if refusal is StoreError else ""

    written = dump(tmp_path)
    assert SECRET.casefold() not in written.casefold()
    assert SECRET.casefold() not in shown.casefold()
    if refusal is None and (operation, path) not in NOT_KEPT:
        assert PLACEHOLDER in written, "the field never reached the store, so nothing was tested"


async def test_a_claim_older_than_the_secret_still_matches_and_is_confirmed_redacted(
    tmp_path: Path,
) -> None:
    document = Entity(
        type=EntityType.URL, value=f"https://a.example/{SECRET}", attributes={"seen": SECRET}
    )
    async with await Store.open(tmp_path, redactor=Redactor()) as store, store.write() as tx:
        await tx.add_investigation(CASE)
        evidence = await tx.record_evidence(AnalystInput(CASE, "typed"))
        claim = NewClaim(document, confidence=0.5, rationale="seen", evidence=[evidence])
        old = await tx.propose_claim(claim, investigation=CASE, proposal_key="k")

    redactor = Redactor({"keys.demo": SECRET})
    async with await Store.open(tmp_path, redactor=redactor) as store, store.write() as tx:
        retry = await tx.propose_claim_with_outcome(claim, investigation=CASE, proposal_key="k")
        equivalent = await tx.propose_claim_with_outcome(claim, investigation=CASE)
        confirmed = await tx.confirm_claim(old.id, investigation=CASE)
        assert isinstance(confirmed.fact, VanteId)
        fact = await tx.get_entity(confirmed.fact)

    assert (retry.claim.id, retry.outcome) == (old.id, ProposalOutcome.RETRY)
    assert (equivalent.claim.id, equivalent.outcome) == (old.id, ProposalOutcome.EQUIVALENT)
    assert fact.value == fact.normalized_key == f"https://a.example/{PLACEHOLDER}"
    assert fact.attributes == {"seen": PLACEHOLDER}


async def test_a_message_quoting_a_secret_is_recorded_once_per_key(
    store: Store, stored: Stored
) -> None:
    async with store.write() as tx:
        first = await tx.record_analyst_message(CASE, key="m1", text=f"use {SECRET}")
        again = await tx.record_analyst_message(CASE, key="m1", text=f"use {SECRET}")
    assert first == again


async def test_a_snapshot_attribute_named_by_a_secret_is_replaced_by_the_next_run(
    store: Store, stored: Stored
) -> None:
    name = f"by {SECRET}"
    later = replace(samples(stored)[AdapterRun], started_at=LATER, ended_at=LATER)
    entity = Entity(type=EntityType.DOMAIN, value="example.com", attributes={name: "old"})
    async with store.write() as tx:
        found = await tx.upsert_entity(entity, evidence=stored.run, snapshot_attributes=[name])
        assert found.attributes == {f"by {PLACEHOLDER}": "old"}
        gone = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="example.com"),
            evidence=await tx.record_evidence(later),
            snapshot_attributes=[name],
        )
    assert gone.attributes == {}


@pytest.mark.parametrize(
    ("secret", "write"),
    [
        (
            "abcdefgh",
            lambda tx, run: tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="ABCDEFGH.example"), evidence=run
            ),
        ),
        (
            "ABCDEFGH",
            lambda tx, run: tx.upsert_registry_entity(
                EntityRecord(
                    ref="x",
                    type=EntityType.ORGANIZATION,
                    value="Acme",
                    identifiers=("gb-coh:abcdefgh",),
                ),
                evidence=run,
            ),
        ),
    ],
    ids=["normalized key", "registry identifier"],
)
async def test_an_identifier_that_becomes_a_secret_when_normalized_is_refused(
    tmp_path: Path, secret: str, write: Callable[[Transaction, VanteId], Awaitable[object]]
) -> None:
    async with await Store.open(tmp_path, redactor=Redactor({"keys.demo": secret})) as store:
        async with store.write() as tx:
            await tx.add_investigation(CASE)
            evidence = await tx.record_evidence(AnalystInput(CASE, "typed"))
        with pytest.raises(StoreError, match="identifier contains a configured secret"):
            async with store.write() as tx:
                await write(tx, evidence)
    assert secret not in dump(tmp_path)


async def test_an_identifier_a_placeholder_would_make_invalid_is_refused(
    store: Store, stored: Stored, tmp_path: Path
) -> None:
    entity = Entity(type=EntityType.DOMAIN, value=f"{SECRET}.example")
    with pytest.raises(StoreError, match="cannot redact a configured secret") as refused:
        async with store.write() as tx:
            await tx.upsert_entity(entity, evidence=stored.run)
    assert SECRET not in str(refused.value)
    assert SECRET.casefold() not in dump(tmp_path).casefold()
