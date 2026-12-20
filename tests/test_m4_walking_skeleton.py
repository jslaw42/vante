"""The M4 walking skeleton (#147): two investigations, offline review and a restart.

Each test exercises one exit criterion of docs/m4.md through the session, the store and
`new_investigation`, with scripted model replies and fake adapters. pytest-socket blocks the
network, so a call that slips past a block fails loudly instead of leaving the machine.
"""

import asyncio
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn
from fake_terminal import PanelOutput, create_pipe_input
from langchain_core.messages import ToolMessage
from rich.console import Console
from test_session import (
    FOUND_WWW,
    active_subfinder_registry,
    dns_transport,
    environment,
    fixture_registry,
    install_model,
    setup_project,
)
from test_session_claim_notices import notices
from test_session_claims import sections
from test_session_merges import dump
from test_session_usage import row, table_rows

from vante.adapters.registry import Registry
from vante.blackboard import Blackboard
from vante.config import ModelRole, load_config
from vante.project import CHECKPOINTS_NAME, INVESTIGATIONS_DIR, new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.session import run_session
from vante.specialists import specialist_capabilities
from vante.store import (
    Actor,
    AnalystInput,
    ClaimStatus,
    EvidenceKind,
    LeadState,
    Relation,
    Store,
)

__all__ = ["environment"]

MESSAGE = "Jane Doe works at Acme Corp"


@dataclass
class Session:
    """What one session printed, and the fakes it ran against."""

    out: str
    containers: FakeContainerCli


@dataclass
class Fakes:
    registry: Registry | None = None
    containers: FakeContainerCli = field(default_factory=lambda: FakeContainerCli(stdout=FOUND_WWW))


async def session(
    project: Path,
    investigation: str,
    lines: str,
    *steps: tuple[str, str],
    fakes: Fakes | None = None,
    finished: int = 0,
    started: asyncio.Event | None = None,
) -> Session:
    """Open `investigation`, type `lines`, then answer each `(marker, reply)` step in turn.

    A marker counts once it appears in the transcript or on the bottom panel as often as the
    steps so far have waited for it, so a repeated question waits for its own appearance.
    `finished` waits for that many leads to finish before quitting.
    """
    fakes = fakes or Fakes()
    buf = io.StringIO()
    console = Console(file=buf, width=240, no_color=True, highlight=False)
    panel = PanelOutput(columns=240)
    done = 0
    all_done = asyncio.Event()

    async def on_finish(_session: object, _finished: object) -> None:
        nonlocal done
        done += 1
        if done >= finished:
            all_done.set()

    waited: dict[str, int] = {}
    with create_pipe_input() as pipe:
        task = asyncio.create_task(
            run_session(
                project,
                investigation,
                registry=fakes.registry or fixture_registry(),
                containers=fakes.containers,
                transport=dns_transport(),
                prompt_input=pipe,
                prompt_output=panel,
                console=console,
                on_lead_finished=on_finish,
            )
        )
        try:
            async with asyncio.timeout(10):
                pipe.send_text(lines)
                for marker, reply in steps:
                    waited[marker] = waited.get(marker, 0) + 1
                    while (buf.getvalue() + panel.text).count(marker) < waited[marker]:
                        await asyncio.sleep(0.01)
                    pipe.send_text(reply)
                if started is not None:
                    await started.wait()
                if finished:
                    await all_done.wait()
        finally:
            pipe.send_text("/quit\ny\n")  # y cancels a job still running
            await asyncio.wait_for(task, 10)
    return Session(buf.getvalue(), fakes.containers)


def proposal(name: str, *, cites_message: bool = True, **args: Any) -> ScriptedCall:
    return ScriptedCall(
        name,
        {"confidence": 0.8, "rationale": "the analyst said so", "cites_message": cites_message}
        | args,
    )


def person(value: str, **extra: Any) -> ScriptedCall:
    return proposal("propose_entity", type="person", value=value, **extra)


def organization(value: str, **extra: Any) -> ScriptedCall:
    return proposal("propose_entity", type="organization", value=value, **extra)


def relation(source: str, type_: str, target: str, **extra: Any) -> ScriptedCall:
    return proposal("propose_relation", source=source, type=type_, target=target, **extra)


def tool_answers(model: ScriptedChatModel) -> list[dict[str, Any]]:
    """Every proposal tool result the model has been shown, in order, without repeats."""
    seen: dict[str, dict[str, Any]] = {}
    for call in model.calls:
        for message in call.messages:
            if isinstance(message, ToolMessage) and message.tool_call_id not in seen:
                seen[message.tool_call_id] = json.loads(str(message.content))
    return list(seen.values())


def claim_id(number: int) -> VanteId:
    return VanteId.parse(f"c{number}")


async def blackboard(project: Path) -> Blackboard:
    config = load_config(project_dir=project)
    caps = await specialist_capabilities(config, fixture_registry(), FakeContainerCli())
    return Blackboard.from_config(config, caps)


async def two_investigations(tmp_path: Path) -> Path:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    return project


async def test_claims_from_one_message_are_reviewed_elsewhere_and_survive_checkpoint_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 1."""
    project = await two_investigations(tmp_path)
    async with await Store.open(project) as store:
        leads_before = {inv: await store.list_leads(inv) for inv in ("acme", "beta")}
        seeds_before = {inv: await store.seeds(inv) for inv in ("acme", "beta")}
        evidence_before = await store.list_evidence()

    # One message, one turn: two entities and the relation linking them. The model then
    # retries the relation in its next reply and gets c3 back. (Only a replayed tool call
    # identifies a soft entity such as a person: two namesakes can share a message.)
    employed_by = relation("c1", "employed_by", "c2")
    extractor = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(person("Jane Doe"), organization("Acme Corp"))),
            ScriptedTurn(tool_calls=(employed_by,)),
            ScriptedTurn(tool_calls=(employed_by,)),
            "Proposed c1, c2 and c3 for your review.",
        ]
    )
    install_model(monkeypatch, lambda *_: extractor)
    extracted = await session(project, "acme", f"{MESSAGE}\n", ("for your review.", ""))

    assert len(extractor.calls) == 4  # the ordinary turn, with no separate extraction call
    assert notices(extracted.out) == [
        "Proposed c1 for review: person: Jane Doe",
        "Proposed c2 for review: organization: Acme Corp",
        "Proposed c3 for review: c1 -[employed_by]-> c2",
    ]
    assert [(a["claim"], a["status"]) for a in tool_answers(extractor)] == [
        ("c1", "proposed"),
        ("c2", "proposed"),
        ("c3", "proposed"),
        ("c3", "proposed"),
    ]
    async with await Store.open(project) as store:
        claims = await store.claims()
        (said,) = [e for e in await store.list_evidence() if e not in evidence_before]
    assert said.record == AnalystInput("acme", MESSAGE)
    assert [c.asserts for c in claims] == [
        Entity(type=EntityType.PERSON, value="Jane Doe"),
        Entity(type=EntityType.ORGANIZATION, value="Acme Corp"),
        Relation(RelationType.EMPLOYED_BY, claim_id(1), claim_id(2)),
    ]
    assert {(c.evidence, c.originating_investigation) for c in claims} == {((said.id,), "acme")}

    # Review from beta, with no model at all: inspect, reject one, confirm another.
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    reviewed = await session(
        project, "beta", "/claims\n/claims c3\n/reject c3 not at Acme\n/confirm c1\n"
    )
    assert "no lead model" in reviewed.out
    assert "c1 (Jane Doe) employed_by c2 (Acme Corp)" in reviewed.out
    assert "Origin: acme" in reviewed.out
    assert f"{said.id}" in reviewed.out
    assert "Rejected c3 (c1 (Jane Doe) employed_by c2 (Acme Corp))." in reviewed.out
    assert "Confirmed c1 (person: Jane Doe) in beta" in reviewed.out
    assert "Confirming adds no seed and starts no work." in reviewed.out

    # Lose the checkpoints, then reopen acme. The model proposes the rejected relation again
    # from the same evidence and gets the rejection back, never a reopened claim.
    (project / CHECKPOINTS_NAME).unlink()
    again = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    relation(
                        "c1", "employed_by", "c2", cites_message=False, evidence=[str(said.id)]
                    ),
                )
            ),
            "c3 was rejected.",
        ]
    )
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    install_model(monkeypatch, lambda *_: again)
    reopened = await session(
        project,
        "acme",
        "/claims all\n/claims c3\nIs Jane at Acme Corp?\n",
        ("c3 was rejected.", ""),
    )

    assert MESSAGE not in [m.text for m in again.calls[0].messages]  # the thread is gone
    assert [(a["claim"], a["status"]) for a in tool_answers(again)] == [("c3", "rejected")]
    assert notices(reopened.out) == []
    assert "Decision: rejected at " in reopened.out
    assert "in beta · reason: not at Acme" in reopened.out
    async with await Store.open(project) as store:
        after = await store.claims()
        jane = await store.get_claim(claim_id(1))
        assert isinstance(jane.fact, VanteId)
        jane_evidence = (await store.get_entity(jane.fact)).evidence
        audit = await store.audit_log()
        evidence_after = await store.list_evidence()
        leads_after = {inv: await store.list_leads(inv) for inv in ("acme", "beta")}
        seeds_after = {inv: await store.seeds(inv) for inv in ("acme", "beta")}
    assert [(str(c.id), c.status) for c in after] == [
        ("c1", ClaimStatus.CONFIRMED),
        ("c2", ClaimStatus.PROPOSED),
        ("c3", ClaimStatus.REJECTED),
    ]
    assert after[2].evidence == (said.id,)
    assert said.id in jane_evidence
    decisions = [
        (e.investigation, e.action, e.subject) for e in audit if e.action.startswith("claim_")
    ]
    assert decisions == [
        ("beta", "claim_rejected", claim_id(3)),
        ("beta", "claim_confirmed", claim_id(1)),
    ]
    # Only the confirmation added evidence: the analyst's decision, never model output.
    added = [e for e in evidence_after if e not in [*evidence_before, said]]
    assert [e.kind for e in added] == [EvidenceKind.ANALYST_INPUT]
    # No decision or proposal seeded anything or started work.
    assert seeds_after == seeds_before
    assert leads_after == leads_before
    for out in (extracted, reviewed, reopened):
        assert out.containers.runs == []


@dataclass(frozen=True)
class People:
    """Jane Doe and J. Doe, confirmed as entities and then merged by the confirmed same_as c7."""

    jane: VanteId
    j_doe: VanteId
    reviewed: Session
    cancelled: Session
    merged: Session
    before_cancel: list[tuple[object, ...]]
    after_cancel: list[tuple[object, ...]]


async def merged_people(project: Path, monkeypatch: pytest.MonkeyPatch) -> People:
    """Extract two people and two employers, decide them in beta, then merge the people."""
    extractor = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    person("Jane Doe"),
                    organization("Acme Corp"),
                    person("J. Doe"),
                    organization("Globex"),
                )
            ),
            ScriptedTurn(
                tool_calls=(
                    relation("c1", "employed_by", "c2"),
                    relation("c3", "employed_by", "c4"),
                )
            ),
            "Proposed c1 to c6.",
        ]
    )
    install_model(monkeypatch, lambda *_: extractor)
    await session(
        project,
        "acme",
        "Jane Doe works at Acme Corp and J. Doe at Globex\n",
        ("Proposed c1 to c6.", ""),
    )

    reviewed = await session(
        project,
        "beta",
        "/confirm c5\n/confirm c1\n/confirm c2\n/confirm c5\n"
        "/reject c4 a shell company\n/claims c6\n/confirm c6\n/confirm c3\n",
    )
    async with await Store.open(project) as store:
        jane = (await store.get_claim(claim_id(1))).fact
        j_doe = (await store.get_claim(claim_id(3))).fact
    assert isinstance(jane, VanteId)
    assert isinstance(j_doe, VanteId)

    same_as = relation(str(j_doe), "same_as", str(jane), rationale="the same photo")
    merger = ScriptedChatModel(script=[ScriptedTurn(tool_calls=(same_as,)), "Proposed c7."])
    install_model(monkeypatch, lambda *_: merger)
    proposed = await session(
        project, "acme", "Both profiles show the same photo\n", ("Proposed c7.", "")
    )
    assert notices(proposed.out) == [f"Proposed c7 for review: {j_doe} -[same_as]-> {jane}"]
    async with await Store.open(project) as store:
        async with store.write() as tx:
            linked = await tx.create_lead(
                "beta",
                specialist="review",
                subjects=[j_doe],
                rationale="review the second identity",
                proposed_by=Actor.ANALYST,
            )
        before_leads = [lead.id for lead in await store.list_leads("beta")]
        before_seeds = [seed.id for seed in await store.seeds("beta")]
    before_cancel = dump(project)
    cancelled = await session(
        project, "acme", "/confirm c7\n", ("[y/N]", "n\n"), ("Merge cancelled", "")
    )
    after_cancel = dump(project)
    # Confirm from beta, so the acting investigation differs from the origin.
    merged = await session(project, "beta", "/confirm c7\n", ("[y/N]", "y\n"), ("redirects", ""))
    async with await Store.open(project) as store:
        assert (await store.get_lead(linked.id)).subjects == (jane,)
        assert [lead.id for lead in await store.list_leads("beta")] == before_leads
        assert [seed.id for seed in await store.seeds("beta")] == before_seeds
    return People(jane, j_doe, reviewed, cancelled, merged, before_cancel, after_cancel)


async def test_relations_wait_for_their_endpoints_and_a_merge_asks_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 2."""
    project = await two_investigations(tmp_path)

    people = await merged_people(project, monkeypatch)

    review = people.reviewed.out
    assert "confirm c1 first" in review.split("Confirmed c1")[0]
    assert "Confirmed c5 (" in review
    assert "c6 is now blocked: endpoint c4 was rejected" in review
    assert "Blocked: endpoint c4 was rejected, so this relation can't be confirmed." in review
    assert "c6 is blocked: endpoint c4 was rejected" in review
    assert f"Confirmed c3 (person: J. Doe) in beta: fact {people.j_doe}." in review
    assert people.jane.number < people.j_doe.number

    assert f"Keeps {people.jane} (person: Jane Doe), the oldest ID" in people.cancelled.out
    assert f"{people.j_doe} will redirect to {people.jane}" in people.cancelled.out
    assert f"Evidence {people.jane} gains:" in people.cancelled.out
    assert f"No relations of {people.j_doe} move" in people.cancelled.out
    assert "Merge cancelled; c7 stays proposed and nothing changed." in people.cancelled.out
    assert people.after_cancel == people.before_cancel
    assert (
        f"Confirmed c7 in beta: merged {people.j_doe} into {people.jane}; "
        f"{people.j_doe} now redirects to {people.jane}." in people.merged.out
    )

    # Reopen without checkpoints: both IDs resolve to the survivor, with all its evidence.
    (project / CHECKPOINTS_NAME).unlink()
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    reopened = await session(
        project, "acme", f"/entity {people.j_doe}\n/entity {people.jane}\n/claims c7\n"
    )
    async with await Store.open(project) as store:
        survivor = await store.get_entity(people.j_doe)
        assert survivor == await store.get_entity(people.jane)
        employers = {r.target for r in await store.relations_of(people.j_doe)}
        claims = {str(cl.id): cl.status for cl in await store.claims()}
        audit = [(e.investigation, e.action, e.subject) for e in await store.audit_log()]
    assert survivor.id == people.jane
    assert len(employers) == 1  # employed_by Acme Corp; Globex was rejected
    assert claims == {
        "c1": ClaimStatus.CONFIRMED,
        "c2": ClaimStatus.CONFIRMED,
        "c3": ClaimStatus.CONFIRMED,
        "c4": ClaimStatus.REJECTED,
        "c5": ClaimStatus.CONFIRMED,
        "c6": ClaimStatus.PROPOSED,
        "c7": ClaimStatus.CONFIRMED,
    }
    assert ("beta", "claim_confirmed", claim_id(7)) in audit
    assert f"{people.jane} (person): Jane Doe\nMerged: {people.j_doe} -> {people.jane}" in (
        reopened.out
    )
    assert f"fact {people.jane}" in reopened.out


async def test_a_confirmed_entity_seeds_each_investigation_once_even_through_a_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 3."""
    project = await two_investigations(tmp_path)
    people = await merged_people(project, monkeypatch)
    async with await Store.open(project) as store:
        evidence_before = len((await store.get_entity(people.jane)).evidence)

    acme = await session(
        project,
        "acme",
        f"/seed {people.jane}\n/seed {people.jane}\n/seed {people.j_doe}\n"
        "/seed domain:EXAMPLE.com\n/seed c1\n/seed c4\n",
    )
    beta = await session(project, "beta", f"/seed {people.j_doe}\n/seed {people.jane}\n")

    jane = f"{people.jane} (person: Jane Doe)"
    assert acme.out.count(f"Seeded {jane}.") == 1
    assert acme.out.count(f"{jane} is already a seed of acme; nothing added.") == 2
    assert "e1 (domain: example.com) is already a seed of acme; nothing added." in acme.out
    assert f"c1 was confirmed as {people.jane}; seed {people.jane}" in acme.out
    assert "c4 was rejected; only a confirmed entity can be a seed" in acme.out
    assert beta.out.count(f"Seeded {jane}.") == 1
    assert f"{jane} is already a seed of beta; nothing added." in beta.out
    async with await Store.open(project) as store:
        seeds = {inv: [s.id for s in await store.seeds(inv)] for inv in ("acme", "beta")}
        audit = await store.audit_log()
        survivor = await store.get_entity(people.j_doe)
    assert seeds == {
        "acme": [VanteId.parse("e1"), people.jane],
        "beta": [VanteId.parse("e2"), people.jane],
    }
    added = [(e.investigation, e.subject) for e in audit if e.action == "seed_added"]
    assert added.count(("acme", people.jane)) == 1
    assert added.count(("beta", people.jane)) == 1
    # One analyst evidence record per addition, none for the repeats.
    assert len(survivor.evidence) == evidence_before + 2

    # Duplicate typed seeds at creation: one seed, one addition and one proposal.
    created = await new_investigation(
        project,
        "gamma",
        ["domain:example.com", "domain:Example.COM.", "e1"],
        purpose="Again",
        blackboard=lambda: blackboard(project),
    )
    async with await Store.open(project) as store:
        gamma = await store.seeds("gamma")
        gamma_audit = await store.audit_log("gamma")
        acme_seeds = await store.seeds("acme")
    assert [s.id for s in gamma] == [VanteId.parse("e1")]
    assert [e.subject for e in gamma_audit if e.action == "seed_added"] == [VanteId.parse("e1")]
    assert VanteId.parse("e1") in [s.id for s in acme_seeds]
    assert [s.id for s in created.seeds] == [VanteId.parse("e1")]
    assert [(lead.specialist, lead.subjects) for lead in created.proposals] == [
        ("infra-mapper", (VanteId.parse("e1"),))
    ]


class GatedModel(ScriptedChatModel):
    """A specialist that never answers, so its lead stays running until the session quits."""

    started: asyncio.Event

    @override
    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def models(
    monkeypatch: pytest.MonkeyPatch, specialist: ScriptedChatModel, lead: ScriptedChatModel
) -> None:
    install_model(
        monkeypatch, lambda role, *_: specialist if role is ModelRole.SPECIALIST else lead
    )


def finishing(leads: int) -> ScriptedChatModel:
    finish = ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))
    return ScriptedChatModel(script=[finish] * leads)


async def leads_by_subject(project: Path, investigation: str) -> dict[str, tuple[str, LeadState]]:
    """Each lead of `investigation` as `subject value -> (lead ID, state)`."""
    async with await Store.open(project) as store:
        result: dict[str, tuple[str, LeadState]] = {}
        for lead in await store.list_leads(investigation):
            (subject,) = lead.subjects
            result[(await store.get_entity(subject)).value] = (str(lead.id), lead.state)
        return result


async def test_auto_approval_follows_policy_and_scope_and_blocked_work_calls_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 4."""
    project = await two_investigations(tmp_path)
    (project / INVESTIGATIONS_DIR / "beta" / "vante.toml").write_text("allow_active = true\n")
    chat = ScriptedChatModel(script=["Noted."] * 20)
    widened = active_subfinder_registry(tmp_path)  # infra-mapper's subfinder became active

    # acme is passive: infra-mapper is passive too, so passive and on approve it.
    specialist = finishing(2)
    models(monkeypatch, specialist, chat)
    passive = await session(
        project,
        "acme",
        "/auto\n/seed domain:a.example\n/auto passive\n/leads\n/seed domain:b.example\n"
        "/auto on\n/seed domain:c.example\n",
        finished=2,
    )
    acme = await leads_by_subject(project, "acme")
    assert "Auto-approve policy: off" in passive.out
    assert acme["example.com"][1] is LeadState.PROPOSED  # the backlog stays as it was
    assert acme["a.example"][1] is LeadState.PROPOSED
    assert acme["b.example"][1] is LeadState.DONE
    assert acme["c.example"][1] is LeadState.DONE
    assert f"Proposed {acme['a.example'][0]} (infra-mapper)" in passive.out
    assert f"Auto-approved {acme['b.example'][0]} (infra-mapper)" in passive.out
    assert f"Auto-approved {acme['c.example'][0]} (infra-mapper)" in passive.out
    assert len(specialist.calls) == 2

    # beta permits active work, and infra-mapper is now active: only on approves it.
    specialist = finishing(1)
    models(monkeypatch, specialist, chat)
    active = await session(
        project,
        "beta",
        "/auto\n/seed domain:d.example\n/auto passive\n/seed domain:e.example\n"
        "/auto on\n/seed domain:f.example\n",
        fakes=Fakes(registry=widened),
        finished=1,
    )
    beta = await leads_by_subject(project, "beta")
    assert "Auto-approve policy: off (this session)" in active.out
    assert "investigation scope (active (allow_active = true" in active.out
    assert beta["d.example"][1] is LeadState.PROPOSED
    assert beta["e.example"][1] is LeadState.PROPOSED
    assert beta["f.example"][1] is LeadState.DONE
    assert len(specialist.calls) == 1

    # acme refuses active work under any policy: proposals wait with a reason, and neither
    # approval nor a manual run reaches the model or a container.
    # Reports on the leads that finished earlier still reach the lead agent.
    nothing = ScriptedChatModel(script=[])
    models(monkeypatch, nothing, chat)
    denied = await session(
        project,
        "acme",
        f"/auto on\n/seed domain:g.example\n/approve {acme['a.example'][0]}\n"
        "/run infra-mapper e1\n/leads\n/status\n",
        fakes=Fakes(registry=widened),
    )
    refusal = "active scope isn't permitted in this investigation"
    assert f"Waits for review: {refusal}" in denied.out
    assert f"widened from passive to active scope since {acme['a.example'][0]}" in denied.out
    assert f"Specialist 'infra-mapper' is active: {refusal}" in denied.out
    assert "active (not permitted)" in denied.out  # /leads
    assert "Investigation scope: passive" in denied.out
    assert (await leads_by_subject(project, "acme"))["g.example"][1] is LeadState.PROPOSED
    assert nothing.calls == []
    assert denied.containers.runs == []

    # Quit while an auto-approved lead runs, then resume once infra-mapper has become active:
    # the lead is held for review before anything calls out.
    started = asyncio.Event()
    models(monkeypatch, GatedModel(script=[], started=started), chat)
    gated = await session(
        project,
        "acme",
        "/auto passive\n/seed domain:h.example\n",
        started=started,  # Approval alone does not mean the specialist has started.
    )
    assert "1 job is still running" in gated.out
    (held_id, left) = (await leads_by_subject(project, "acme"))["h.example"]
    assert left is LeadState.APPROVED
    models(monkeypatch, nothing, chat)
    resumed = await session(
        project,
        "acme",
        "/auto\n",
        ("held for review", ""),
        fakes=Fakes(registry=widened),
    )
    assert f"Lead {held_id} held for review: specialist 'infra-mapper' widened" in resumed.out
    assert "Auto-approve policy: off" in resumed.out  # the earlier change was for that session
    assert (await leads_by_subject(project, "acme"))["h.example"][1] is LeadState.PROPOSED
    assert nothing.calls == []
    assert resumed.containers.runs == []

    async with await Store.open(project) as store:
        audit = await store.audit_log()
    auto = [
        (e.investigation, e.details.get("policy")) for e in audit if e.actor is Actor.AUTO_APPROVE
    ]
    assert auto == [("acme", "passive"), ("acme", "on"), ("beta", "on"), ("acme", "passive")]


async def test_usage_adds_up_across_sessions_and_reads_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 5."""
    project = await two_investigations(tmp_path)

    # First session: a chat turn that also proposes a claim, then l1 runs with a specialist
    # whose provider reports no usage, and the lead agent reports on it.
    lead = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(person("Jane Doe"),), input_tokens=100, output_tokens=20),
            ScriptedTurn("Proposed c1.", input_tokens=120, output_tokens=10),
            ScriptedTurn("l1 found nothing new.", input_tokens=50, output_tokens=5),
            ScriptedTurn("Brief.", input_tokens=40, output_tokens=4),
        ]
    )
    finish = ScriptedCall("finish", {"report": "Nothing new."})
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(finish,), input_tokens=None, output_tokens=None)]
    )
    models(monkeypatch, specialist, lead)
    await session(
        project,
        "acme",
        "Jane Doe runs example.com\n",
        ("Proposed c1.", "/approve l1\n"),
        ("l1 found nothing new.", ""),
        finished=1,
    )
    assert lead.exhausted

    # Second session: a provider that reports neither counts nor its model.
    silent = ScriptedChatModel(
        model_name=None, script=[ScriptedTurn("Hello.", input_tokens=None, output_tokens=None)]
    )
    models(monkeypatch, silent, silent)
    await session(project, "acme", "Hi\n", ("Hello.", ""))
    # A reported zero from a third session remains distinct from missing usage.
    zero = ScriptedChatModel(
        model_name="zero-model", script=[ScriptedTurn("Zero.", input_tokens=0, output_tokens=0)]
    )
    models(monkeypatch, zero, zero)
    await session(project, "acme", "Hi again\n", ("Zero.", ""))
    # beta's usage never counts towards acme.
    other = ScriptedChatModel(script=[ScriptedTurn("Elsewhere.", input_tokens=9999)])
    models(monkeypatch, other, other)
    await session(project, "beta", "Hi\n", ("Elsewhere.", ""))

    # Review usage and claims with no LLM configured at all.
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    offline = await session(
        project, "acme", "/usage\n/usage models\n/usage l1\n/status\n/claims\n/claims c1\n"
    )
    by_role, by_model, for_l1, rest = sections(
        offline.out, "› /usage\n", "› /usage models", "› /usage l1", "› /status"
    )[1:]

    assert "no lead model" in offline.out
    # Four lead calls in the first session plus one unreported and one zero-token call.
    assert row(by_role, "lead")[1:] == ["6", "310 (partial)", "39 (partial)", "349 (partial)"]
    assert row(by_role, "specialist")[1:] == ["1", "unknown", "unknown", "unknown"]
    assert row(by_role, "Total")[1:] == ["7", "310 (partial)", "39 (partial)", "349 (partial)"]
    assert "unknown: no call reported it (not zero)" in by_role
    assert "9,999" not in offline.out
    models_table = table_rows(by_model)
    assert models_table[0] == [
        "Endpoint",
        "Model",
        "Reported model",
        "Calls",
        "Input",
        "Output",
        "Total",
    ]
    # The fake provider names no endpoint, so its calls group under "unknown endpoint".
    assert [
        "unknown endpoint",
        FAKE_LEAD,
        "fake-chat-model",
        "5",
        "310 (partial)",
        "39 (partial)",
        "349 (partial)",
    ] in models_table
    assert [
        "unknown endpoint",
        FAKE_LEAD,
        "not reported",
        "1",
        "unknown",
        "unknown",
        "unknown",
    ] in models_table
    assert ["unknown endpoint", FAKE_LEAD, "zero-model", "1", "0", "0", "0"] in models_table
    assert "Usage for l1 · infra-mapper" in for_l1
    assert row(for_l1, "specialist")[1:] == ["1", "unknown", "unknown", "unknown"]
    assert "lead" not in [cells[0] for cells in table_rows(for_l1)]
    assert (
        "LLM usage: 7 calls · input 310 (partial) · output 39 (partial) · "
        "total 349 (partial) tokens · /usage for details"
    ) in rest
    assert "Claims: 1 proposed in this project · /claims to review" in rest
    assert row(rest, "c1")[1:5] == ["proposed", "acme", "0.80", "person: Jane Doe"]
    assert "c1 (entity, proposed): person: Jane Doe" in rest
    assert "analyst_input" in rest
    async with await Store.open(project) as store:
        usage = await store.list_usage("acme")
    assert sorted({row.role for row in usage}) == ["lead", "specialist"]
