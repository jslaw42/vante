"""Claims, merges and seeds in a project with two investigations.

Each test goes through the session, the store and `new_investigation`, with scripted model
replies and fake adapters. pytest-socket blocks the network, so a call that slips past a block
fails loudly instead of leaving the machine.
"""

from dataclasses import dataclass
from pathlib import Path

import pytest
from fake_llm import FAKE_LEAD, ScriptedChatModel, ScriptedTurn, install_model
from session_support import dump, notices
from two_investigations_support import (
    Session,
    blackboard,
    claim_id,
    organization,
    person,
    proposal_answers,
    relation,
    session,
    two_investigations,
)

from vante.project import CHECKPOINTS_NAME, new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    Actor,
    AnalystInput,
    ClaimStatus,
    Evidence,
    EvidenceKind,
    NewLead,
    Relation,
    Store,
)

pytestmark = pytest.mark.usefixtures("session_environment")

MESSAGE = "Jane Doe works at Acme Corp"


async def _extract_claims_from_one_message(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Session, Evidence]:
    """The lead agent turns `MESSAGE` into c1, c2 and c3, all citing the evidence returned."""
    async with await Store.open(project) as store:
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
    assert [(a["claim"], a["status"]) for a in proposal_answers(extractor)] == [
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
    return extracted, said


async def test_claims_from_one_message_are_reviewed_elsewhere_and_survive_checkpoint_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await two_investigations(tmp_path)
    async with await Store.open(project) as store:
        leads_before = {inv: await store.list_leads(inv) for inv in ("acme", "beta")}
        seeds_before = {inv: await store.seeds(inv) for inv in ("acme", "beta")}
        evidence_before = await store.list_evidence()

    extracted, said = await _extract_claims_from_one_message(project, monkeypatch)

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
    assert [(a["claim"], a["status"]) for a in proposal_answers(again)] == [("c3", "rejected")]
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
                "beta", NewLead("review", [j_doe], "review the second identity", Actor.ANALYST)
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
