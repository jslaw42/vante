"""Leads, lead transitions, append-only audit log and LLM usage in the project store."""

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vante.schema import Entity, EntityType, IdKind, RelationType, Scope, VanteId
from vante.store import (
    Actor,
    AdapterRun,
    AnalystInput,
    AuditEntry,
    InvalidTransitionError,
    Lead,
    LeadState,
    Relation,
    Store,
    StoreError,
    UnknownIdError,
    UsageRecord,
)

INVESTIGATION = "acme"


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


async def _add_entity(
    store: Store, entity: Entity, *, investigation: str = INVESTIGATION
) -> VanteId:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(investigation, "seed"))
        stored = await tx.upsert_entity(entity, evidence=evidence)
    return stored.id


async def _add_adapter_run(
    store: Store, adapter: str = "dns", *, investigation: str = INVESTIGATION
) -> VanteId:
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    async with store.write() as tx:
        return await tx.record_evidence(
            AdapterRun(
                investigation=investigation,
                adapter=adapter,
                adapter_version="1.0.0",
                contract_version="1.0",
                image_digest=None,
                command=f"{adapter} example.com",
                started_at=now,
                ended_at=now,
                egress="direct",
                endpoint="https://dns.quad9.net/dns-query",
                exit_status=0,
            )
        )


async def test_audit_log_appends_and_reads_entries_oldest_first(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
        first = await tx.append_audit(
            INVESTIGATION,
            actor=Actor.ANALYST,
            action="investigation_created",
            details={"purpose": "Check perimeter"},
        )
        second = await tx.append_audit(
            INVESTIGATION,
            actor=Actor.AUTO_APPROVE,
            action="policy_changed",
            subject=VanteId(IdKind.LEAD, 1),
            details={"policy": "passive"},
        )
        other_entry = await tx.append_audit(
            "other",
            actor=Actor.SYSTEM,
            action="session_started",
        )

    assert isinstance(first, AuditEntry)
    assert first.investigation == INVESTIGATION
    assert first.actor is Actor.ANALYST
    assert first.action == "investigation_created"
    assert first.subject is None
    assert first.details == {"purpose": "Check perimeter"}
    assert first.recorded_at.tzinfo is not None

    assert second.subject == VanteId(IdKind.LEAD, 1)
    assert second.details == {"policy": "passive"}
    assert second.id > first.id

    assert await store.audit_log(INVESTIGATION) == [first, second]
    assert await store.audit_log(INVESTIGATION, limit=1) == [first]
    assert await store.audit_log("other") == [other_entry]


async def test_audit_log_supports_project_level_entries_without_investigation(
    tmp_path: Path,
) -> None:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            project_entry = await tx.append_audit(
                None,
                actor=Actor.SYSTEM,
                action="run_directories_removed",
                details={"count": 2, "directories": ["aaa", "bbb"]},
            )
            await tx.add_investigation(INVESTIGATION)
            inv_entry = await tx.append_audit(
                INVESTIGATION,
                actor=Actor.ANALYST,
                action="investigation_created",
            )

        assert project_entry.investigation is None
        assert project_entry.actor is Actor.SYSTEM
        assert project_entry.action == "run_directories_removed"
        assert project_entry.details == {"count": 2, "directories": ["aaa", "bbb"]}
        assert await store.audit_log() == [project_entry, inv_entry]
        assert await store.audit_log(limit=1) == [project_entry]
        assert await store.audit_log(INVESTIGATION) == [inv_entry]


async def test_audit_log_validates_inputs(store: Store) -> None:
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.audit_log("nope")

    with pytest.raises(ValueError, match="positive integer"):
        await store.audit_log(INVESTIGATION, limit=0)

    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        async with store.write() as tx:
            await tx.append_audit("nope", actor=Actor.ANALYST, action="ping")

    with pytest.raises(ValueError, match="blank"):
        async with store.write() as tx:
            await tx.append_audit(INVESTIGATION, actor=Actor.ANALYST, action="   ")

    with pytest.raises(StoreError, match="finite"):
        async with store.write() as tx:
            await tx.append_audit(
                INVESTIGATION,
                actor=Actor.SYSTEM,
                action="bad_number",
                details={"score": float("nan")},
            )


async def test_audit_log_is_append_only_in_sqlite(tmp_path: Path) -> None:
    async with await Store.open(tmp_path) as store, store.write() as tx:
        await tx.add_investigation(INVESTIGATION)
        entry = await tx.append_audit(
            INVESTIGATION, actor=Actor.ANALYST, action="investigation_created"
        )

    conn = sqlite3.connect(tmp_path / "vante.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_log SET action = 'tampered' WHERE id = ?", (entry.id,))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log WHERE id = ?", (entry.id,))
        conn.execute("PRAGMA recursive_triggers = OFF")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                """INSERT OR REPLACE INTO audit_log
                   SELECT id, recorded_at, investigation_id, actor, 'tampered', subject_id, details
                   FROM audit_log WHERE id = ?""",
                (entry.id,),
            )
    finally:
        conn.close()


async def test_lead_round_trips_with_subjects_and_run_evidence_ids(store: Store) -> None:
    e1 = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    e2 = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="api.acme.com"))
    e3 = await _add_entity(store, Entity(type=EntityType.IP, value="192.0.2.10"))
    run1 = await _add_adapter_run(store, "dns")
    run2 = await _add_adapter_run(store, "subfinder")

    async with store.write() as tx:
        created = await tx.create_lead(
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[e2, e1, e3, e2],
            rationale="Map infrastructure for newly found hosts",
            scope=Scope.PASSIVE,
            proposed_by=Actor.BLACKBOARD,
            depth=1,
        )
        with_run1 = await tx.add_lead_run(created.id, run1)
        with_runs = await tx.add_lead_run(created.id, run2)
        # Adding the same run evidence twice is idempotent.
        again = await tx.add_lead_run(created.id, run1)

    assert isinstance(created, Lead)
    assert created.id == VanteId.parse("l1")
    assert created.id.kind is IdKind.LEAD
    assert created.investigation == INVESTIGATION
    assert created.specialist == "infra-mapper"
    # Subjects keep insertion order, with duplicates removed.
    assert created.subjects == (e2, e1, e3)
    assert created.rationale == "Map infrastructure for newly found hosts"
    assert created.scope is Scope.PASSIVE
    assert created.proposed_by is Actor.BLACKBOARD
    assert created.depth == 1
    assert created.state is LeadState.PROPOSED
    assert created.result_summary is None
    assert created.error is None
    assert created.runs == ()
    assert created.reported_at is None
    assert created.started_at is None
    assert created.finished_at is None

    assert with_run1.runs == (run1,)
    assert with_runs.runs == (run1, run2)
    assert again == with_runs
    assert await store.get_lead(VanteId.parse("l1")) == with_runs

    [audit] = await store.audit_log(INVESTIGATION)
    assert audit.actor is Actor.BLACKBOARD
    assert audit.action == "lead_proposed"
    assert audit.subject == created.id
    assert audit.details["specialist"] == "infra-mapper"
    assert audit.details["subjects"] == [str(e2), str(e1), str(e3)]


async def test_lead_subjects_follow_entity_merge_redirects(store: Store) -> None:
    older = await _add_entity(store, Entity(type=EntityType.PERSON, value="Jane Doe"))
    newer = await _add_entity(store, Entity(type=EntityType.PERSON, value="J. Doe"))
    org = await _add_entity(store, Entity(type=EntityType.ORGANIZATION, value="Acme Corp"))

    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            specialist="corp-registry",
            subjects=[newer, org],
            rationale="Check corporate filings",
            proposed_by=Actor.LEAD_AGENT,
        )
        ev = await tx.record_evidence(AnalystInput(INVESTIGATION, "confirmed same person"))
        claim = await tx.propose_claim(
            Relation(RelationType.SAME_AS, older, newer),
            investigation=INVESTIGATION,
            confidence=0.95,
            rationale="same person",
            evidence=[ev],
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )

    fetched = await store.get_lead(lead.id)
    assert fetched.subjects == (older, org)


async def test_list_leads_filters_by_investigation_and_state(store: Store) -> None:
    domain = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        first = await tx.create_lead(
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[domain],
            rationale="First",
            proposed_by=Actor.BLACKBOARD,
        )
        second = await tx.create_lead(
            INVESTIGATION,
            specialist="web-researcher",
            subjects=[domain],
            rationale="Second",
            proposed_by=Actor.LEAD_AGENT,
        )
        other_lead = await tx.create_lead(
            "other",
            specialist="infra-mapper",
            subjects=[domain],
            rationale="Other inv",
            proposed_by=Actor.ANALYST,
        )

    assert await store.list_leads(INVESTIGATION) == [first, second]
    assert await store.list_leads(INVESTIGATION, state=LeadState.PROPOSED) == [first, second]
    assert await store.list_leads(INVESTIGATION, state=LeadState.APPROVED) == []
    assert await store.list_leads(
        INVESTIGATION, state=(LeadState.PROPOSED, LeadState.APPROVED)
    ) == [
        first,
        second,
    ]
    assert await store.list_leads(INVESTIGATION, state=()) == []
    assert await store.list_leads("other") == [other_lead]

    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.list_leads("nope")


async def test_create_lead_and_add_lead_run_validate_inputs(store: Store) -> None:
    domain = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        analyst_ev = await tx.record_evidence(AnalystInput(INVESTIGATION, "analyst note"))
    other_run = await _add_adapter_run(store, "dns", investigation="other")

    with pytest.raises(UnknownIdError, match="no lead l99"):
        await store.get_lead(VanteId(IdKind.LEAD, 99))

    with pytest.raises(TypeError, match="lead"):
        await store.get_lead(domain)

    with pytest.raises(ValueError, match="at least one subject"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                specialist="infra-mapper",
                subjects=[],
                rationale="No subjects",
                proposed_by=Actor.ANALYST,
            )

    with pytest.raises(UnknownIdError, match="no entity e99"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                specialist="infra-mapper",
                subjects=[VanteId(IdKind.ENTITY, 99)],
                rationale="Missing subject",
                proposed_by=Actor.ANALYST,
            )

    for bad_proposer in (Actor.AUTO_APPROVE, Actor.SYSTEM):
        with pytest.raises(ValueError, match="proposed_by"):
            async with store.write() as tx:
                await tx.create_lead(
                    INVESTIGATION,
                    specialist="infra-mapper",
                    subjects=[domain],
                    rationale="Invalid proposer",
                    proposed_by=bad_proposer,
                )

    with pytest.raises(ValueError, match="specialist"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                specialist="  ",
                subjects=[domain],
                rationale="Blank specialist",
                proposed_by=Actor.ANALYST,
            )

    with pytest.raises(ValueError, match="rationale"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                specialist="infra-mapper",
                subjects=[domain],
                rationale="   ",
                proposed_by=Actor.ANALYST,
            )

    with pytest.raises(ValueError, match="depth"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                specialist="infra-mapper",
                subjects=[domain],
                rationale="Negative depth",
                proposed_by=Actor.ANALYST,
                depth=-1,
            )

    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[domain],
            rationale="Valid lead",
            proposed_by=Actor.ANALYST,
        )

    with pytest.raises(StoreError, match="adapter_run"):
        async with store.write() as tx:
            await tx.add_lead_run(lead.id, analyst_ev)

    with pytest.raises(StoreError, match="different investigation"):
        async with store.write() as tx:
            await tx.add_lead_run(lead.id, other_run)

    with pytest.raises(UnknownIdError, match="no lead l99"):
        async with store.write() as tx:
            await tx.add_lead_run(VanteId(IdKind.LEAD, 99), other_run)


# Independent spec of the lead lifecycle from ADR-0007 / ADR-0023 / issue #43.
_TRANSITION_CASES = [
    (LeadState.PROPOSED, LeadState.APPROVED, Actor.AUTO_APPROVE),
    (LeadState.PROPOSED, LeadState.DISMISSED, Actor.ANALYST),
    (LeadState.APPROVED, LeadState.RUNNING, Actor.SYSTEM),
    (LeadState.APPROVED, LeadState.DISMISSED, Actor.ANALYST),
    (LeadState.RUNNING, LeadState.DONE, Actor.SYSTEM),
    (LeadState.RUNNING, LeadState.FAILED, Actor.SYSTEM),
    (LeadState.RUNNING, LeadState.APPROVED, Actor.SYSTEM),
    (LeadState.FAILED, LeadState.APPROVED, Actor.ANALYST),
]
_ALLOWED_TRANSITIONS = {(src, dst) for src, dst, _ in _TRANSITION_CASES}

_ALL_TRANSITION_PAIRS: list[tuple[LeadState, LeadState]] = [
    (src, dst) for src in LeadState for dst in LeadState
]

_FORBIDDEN_TRANSITIONS: list[tuple[LeadState, LeadState]] = [
    pair for pair in _ALL_TRANSITION_PAIRS if pair not in _ALLOWED_TRANSITIONS
]


async def _lead_in_state(store: Store, target: LeadState) -> Lead:
    """Create a fresh lead and walk it through valid transitions to `target`."""
    domain = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[domain],
            rationale="Lifecycle test",
            proposed_by=Actor.BLACKBOARD,
        )
        paths: dict[LeadState, list[tuple[LeadState, Actor]]] = {
            LeadState.PROPOSED: [],
            LeadState.APPROVED: [(LeadState.APPROVED, Actor.ANALYST)],
            LeadState.RUNNING: [
                (LeadState.APPROVED, Actor.ANALYST),
                (LeadState.RUNNING, Actor.SYSTEM),
            ],
            LeadState.DONE: [
                (LeadState.APPROVED, Actor.ANALYST),
                (LeadState.RUNNING, Actor.SYSTEM),
                (LeadState.DONE, Actor.SYSTEM),
            ],
            LeadState.FAILED: [
                (LeadState.APPROVED, Actor.ANALYST),
                (LeadState.RUNNING, Actor.SYSTEM),
                (LeadState.FAILED, Actor.SYSTEM),
            ],
            LeadState.DISMISSED: [(LeadState.DISMISSED, Actor.ANALYST)],
        }
        for step, actor in paths[target]:
            lead = await tx.transition_lead(
                lead.id,
                step,
                actor=actor,
                result_summary="finished" if step is LeadState.DONE else None,
                error="timeout" if step is LeadState.FAILED else None,
            )
    return lead


@pytest.mark.parametrize(
    ("from_state", "to_state", "actor"),
    _TRANSITION_CASES,
)
async def test_every_allowed_lead_transition_succeeds_and_writes_one_audit_entry(
    store: Store, from_state: LeadState, to_state: LeadState, actor: Actor
) -> None:
    lead = await _lead_in_state(store, from_state)
    audit_before = await store.audit_log(INVESTIGATION)

    async with store.write() as tx:
        updated = await tx.transition_lead(
            lead.id,
            to_state,
            actor=actor,
            details={"error": "fake", "result_summary": "fake", "note": "kept"},
            result_summary="found 3 subdomains" if to_state is LeadState.DONE else None,
            error="container timed out" if to_state is LeadState.FAILED else None,
        )

    assert updated.state is to_state
    assert updated.updated_at >= lead.updated_at
    assert await store.get_lead(lead.id) == updated

    if to_state is LeadState.RUNNING:
        assert updated.started_at is not None
        assert updated.finished_at is None
    elif to_state is LeadState.DONE:
        assert updated.result_summary == "found 3 subdomains"
        assert updated.error is None
        assert updated.finished_at is not None
    elif to_state is LeadState.FAILED:
        assert updated.error == "container timed out"
        assert updated.result_summary is None
        assert updated.finished_at is not None
    elif from_state is LeadState.FAILED and to_state is LeadState.APPROVED:
        assert updated.error is None
        assert updated.finished_at is None
        assert updated.reported_at is None

    audit_after = await store.audit_log(INVESTIGATION)
    assert len(audit_after) == len(audit_before) + 1
    entry = audit_after[-1]
    assert entry.actor is actor
    assert entry.action == f"lead_{to_state.value}"
    assert entry.subject == lead.id
    assert entry.details["from"] == from_state.value
    assert entry.details["to"] == to_state.value
    assert entry.details["note"] == "kept"
    assert entry.details.get("error") == updated.error
    assert entry.details.get("result_summary") == updated.result_summary


@pytest.mark.parametrize(("from_state", "to_state"), _FORBIDDEN_TRANSITIONS)
async def test_every_disallowed_lead_transition_is_refused_with_nothing_written(
    store: Store, from_state: LeadState, to_state: LeadState
) -> None:
    lead = await _lead_in_state(store, from_state)
    audit_before = await store.audit_log(INVESTIGATION)

    with pytest.raises(InvalidTransitionError):
        async with store.write() as tx:
            await tx.transition_lead(lead.id, to_state, actor=Actor.ANALYST)

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_transition_rolls_back_lead_and_audit_together_on_transaction_failure(
    store: Store,
) -> None:
    lead = await _lead_in_state(store, LeadState.PROPOSED)
    audit_before = await store.audit_log(INVESTIGATION)

    async def _fail_after_transition() -> None:
        async with store.write() as tx:
            await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _fail_after_transition()

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


@pytest.mark.parametrize("to_state", [LeadState.DONE, LeadState.FAILED])
@pytest.mark.parametrize("payload", [None, "", " \t\n"])
async def test_terminal_transition_requires_a_report_or_error(
    store: Store, to_state: LeadState, payload: str | None
) -> None:
    lead = await _lead_in_state(store, LeadState.RUNNING)
    audit_before = await store.audit_log(INVESTIGATION)

    async with store.write() as tx:
        with pytest.raises(
            ValueError, match="result_summary" if to_state is LeadState.DONE else "error"
        ):
            await tx.transition_lead(
                lead.id,
                to_state,
                actor=Actor.SYSTEM,
                result_summary=payload if to_state is LeadState.DONE else None,
                error=payload if to_state is LeadState.FAILED else None,
            )

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_transition_refuses_mismatched_result_summary_or_error_with_nothing_written(
    store: Store,
) -> None:
    lead = await _lead_in_state(store, LeadState.PROPOSED)
    audit_before = await store.audit_log(INVESTIGATION)

    with pytest.raises(ValueError, match="result_summary"):
        async with store.write() as tx:
            await tx.transition_lead(
                lead.id, LeadState.APPROVED, actor=Actor.ANALYST, result_summary="nope"
            )

    with pytest.raises(ValueError, match="error"):
        async with store.write() as tx:
            await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST, error="nope")

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_mark_lead_reported_records_timestamp_only_on_done_or_failed_leads(
    store: Store,
) -> None:
    done_lead = await _lead_in_state(store, LeadState.DONE)
    failed_lead = await _lead_in_state(store, LeadState.FAILED)
    proposed_lead = await _lead_in_state(store, LeadState.PROPOSED)

    async with store.write() as tx:
        reported_done = await tx.mark_lead_reported(done_lead.id)
        reported_failed = await tx.mark_lead_reported(failed_lead.id)

    assert reported_done.reported_at is not None
    assert reported_failed.reported_at is not None
    assert await store.get_lead(done_lead.id) == reported_done

    # Re-approving a reported failed lead clears reported_at so its retry is delivered again.
    async with store.write() as tx:
        retried = await tx.transition_lead(failed_lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
    assert retried.reported_at is None
    assert retried.error is None

    with pytest.raises(StoreError, match="done or failed"):
        async with store.write() as tx:
            await tx.mark_lead_reported(proposed_lead.id)


async def test_usage_records_llm_tokens_per_investigation_and_optional_lead(
    store: Store,
) -> None:
    domain = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        lead = await tx.create_lead(
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[domain],
            rationale="Map infra",
            proposed_by=Actor.BLACKBOARD,
        )
        lead_turn = await tx.record_usage(
            INVESTIGATION,
            role="lead",
            model="anthropic:claude-sonnet-4-6",
            input_tokens=1200,
            output_tokens=350,
        )
        specialist_turn = await tx.record_usage(
            INVESTIGATION,
            lead=lead.id,
            role="specialist",
            model="anthropic:claude-haiku-4-5",
            input_tokens=800,
            output_tokens=0,
        )
        other_turn = await tx.record_usage(
            "other",
            role="report",
            model="anthropic:claude-sonnet-4-6",
            input_tokens=500,
            output_tokens=200,
        )

    assert isinstance(lead_turn, UsageRecord)
    assert lead_turn.investigation == INVESTIGATION
    assert lead_turn.lead is None
    assert lead_turn.role == "lead"
    assert lead_turn.model == "anthropic:claude-sonnet-4-6"
    assert lead_turn.input_tokens == 1200
    assert lead_turn.output_tokens == 350
    assert lead_turn.recorded_at.tzinfo is not None

    assert specialist_turn.lead == lead.id
    assert specialist_turn.output_tokens == 0

    assert await store.list_usage(INVESTIGATION) == [lead_turn, specialist_turn]
    assert await store.list_usage(INVESTIGATION, lead=lead.id) == [specialist_turn]
    assert await store.list_usage("other") == [other_turn]


async def test_usage_validates_inputs(store: Store) -> None:
    domain = await _add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        other_lead = await tx.create_lead(
            "other",
            specialist="infra-mapper",
            subjects=[domain],
            rationale="Other inv",
            proposed_by=Actor.ANALYST,
        )

    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.list_usage("nope")

    with pytest.raises(UnknownIdError, match="no lead l99"):
        await store.list_usage(INVESTIGATION, lead=VanteId(IdKind.LEAD, 99))

    with pytest.raises(StoreError, match="different investigation"):
        async with store.write() as tx:
            await tx.record_usage(
                INVESTIGATION,
                lead=other_lead.id,
                role="specialist",
                model="anthropic:claude-haiku-4-5",
                input_tokens=10,
                output_tokens=5,
            )

    with pytest.raises(ValueError, match="role"):
        async with store.write() as tx:
            await tx.record_usage(
                INVESTIGATION,
                role=" ",
                model="anthropic:claude-haiku-4-5",
                input_tokens=10,
                output_tokens=5,
            )

    with pytest.raises(ValueError, match="model"):
        async with store.write() as tx:
            await tx.record_usage(
                INVESTIGATION,
                role="lead",
                model="",
                input_tokens=10,
                output_tokens=5,
            )

    for bad_in, bad_out in [(-1, 0), (0, -1), (True, 0), (0, False)]:
        with pytest.raises(ValueError, match="tokens"):
            async with store.write() as tx:
                await tx.record_usage(
                    INVESTIGATION,
                    role="lead",
                    model="anthropic:claude-haiku-4-5",
                    input_tokens=bad_in,
                    output_tokens=bad_out,
                )


async def test_usage_keeps_the_returned_model_and_unknown_counts_apart_from_zero(
    store: Store,
) -> None:
    async with store.write() as tx:
        reported = await tx.record_usage(
            INVESTIGATION,
            role="lead",
            model="gateway:gpt-6",
            returned_model="gpt-6-2026-11-01",
            input_tokens=0,
            output_tokens=12,
        )
        unreported = await tx.record_usage(
            INVESTIGATION,
            role="lead",
            model="local:qwen",
            input_tokens=None,
            output_tokens=None,
        )

    assert reported.model == "gateway:gpt-6"
    assert reported.returned_model == "gpt-6-2026-11-01"
    assert (reported.input_tokens, reported.output_tokens) == (0, 12)
    assert unreported.returned_model is None
    assert (unreported.input_tokens, unreported.output_tokens) == (None, None)
    assert await store.list_usage(INVESTIGATION) == [reported, unreported]


@pytest.mark.parametrize("from_state", [LeadState.PROPOSED, LeadState.APPROVED])
async def test_holding_a_lead_returns_it_for_review_with_its_current_scope_and_audits_why(
    store: Store, from_state: LeadState
) -> None:
    lead = await _lead_in_state(store, from_state)

    async with store.write() as tx:
        held = await tx.hold_lead(lead.id, scope=Scope.ACTIVE, reason="its scope widened")

    assert held.state is LeadState.PROPOSED
    assert held.scope is Scope.ACTIVE
    assert await store.get_lead(lead.id) == held
    entry = (await store.audit_log(INVESTIGATION))[-1]
    assert (entry.actor, entry.action, entry.subject) == (Actor.SYSTEM, "lead_held", lead.id)
    assert entry.details == {
        "from": from_state.value,
        "to": "proposed",
        "scope_from": "passive",
        "scope_to": "active",
        "reason": "its scope widened",
    }


async def test_holding_a_failed_lead_keeps_it_failed_with_its_current_scope(store: Store) -> None:
    lead = await _lead_in_state(store, LeadState.FAILED)

    async with store.write() as tx:
        held = await tx.hold_lead(lead.id, scope=Scope.ACTIVE, reason="its scope widened")

    assert held.state is LeadState.FAILED
    assert held.scope is Scope.ACTIVE
    assert held.error == lead.error
    entry = (await store.audit_log(INVESTIGATION))[-1]
    assert (entry.action, entry.details["from"], entry.details["to"]) == (
        "lead_held",
        "failed",
        "failed",
    )


@pytest.mark.parametrize("from_state", [LeadState.RUNNING, LeadState.DONE, LeadState.DISMISSED])
async def test_only_a_lead_waiting_for_review_can_be_held(
    store: Store, from_state: LeadState
) -> None:
    lead = await _lead_in_state(store, from_state)
    audit_before = await store.audit_log(INVESTIGATION)

    with pytest.raises(InvalidTransitionError):
        async with store.write() as tx:
            await tx.hold_lead(lead.id, scope=Scope.ACTIVE, reason="widened")

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before
