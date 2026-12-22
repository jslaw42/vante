"""Reviewing project claims in the session: `/claims` lists and inspects them, offline."""

import io
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from rich.console import Console
from test_session import environment, saved_transcript, scripted_session, setup_project
from test_session_usage import row, table_rows

from vante.project import new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import AnalystInput, Relation, Store
from vante.store.store import DATABASE_NAME

__all__ = ["environment"]

JANE = Entity(type=EntityType.PERSON, value="Jane Doe")
ACME_CORP = Entity(type=EntityType.ORGANIZATION, value="Acme Corp")
HISTORICAL = Entity(type=EntityType.PERSON, value="John Roe")


@dataclass(frozen=True)
class Claims:
    jane: VanteId
    acme_corp: VanteId
    employed_by: VanteId
    historical: VanteId
    said: VanteId


async def mixed_claims(project: Path) -> Claims:
    """Claims from two investigations: c1 confirmed, c2 rejected, c3 blocked on c2, c4 historical.

    The analyst said it in `acme`, but `beta` proposed the relation between the
    two entity claims. c4 predates recorded origins, so its origin is unknown.
    """
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    async with await Store.open(project) as store:
        async with store.write() as tx:
            said = await tx.record_evidence(AnalystInput("acme", "Jane Doe works at Acme Corp"))
            jane = await tx.propose_claim(
                JANE, investigation="acme", confidence=0.9, rationale="named", evidence=[said]
            )
            acme_corp = await tx.propose_claim(
                ACME_CORP, investigation="acme", confidence=0.6, rationale="named", evidence=[said]
            )
            employed_by = await tx.propose_claim(
                Relation(RelationType.EMPLOYED_BY, jane.id, acme_corp.id),
                investigation="beta",
                confidence=0.75,
                rationale="works at",
                evidence=[said],
            )
            historical = await tx.propose_claim(
                HISTORICAL, investigation="acme", confidence=0.4, rationale="old", evidence=[said]
            )
        async with store.write() as tx:
            await tx.confirm_claim(jane.id, investigation="acme")
        async with store.write() as tx:
            await tx.reject_claim(acme_corp.id, investigation="acme")
    conn = sqlite3.connect(project / DATABASE_NAME)
    with conn:
        conn.execute(
            "UPDATE claims SET originating_investigation_id = NULL WHERE id = ?",
            (historical.id.number,),
        )
    conn.close()
    return Claims(jane.id, acme_corp.id, employed_by.id, historical.id, said)


async def review(project: Path, lines: str) -> str:
    """Run `lines` in a session wide enough that table cells don't wrap."""
    buf = io.StringIO()
    return await scripted_session(
        project, lines, capture=(Console(file=buf, width=240, no_color=True), buf)
    )


def sections(out: str, *markers: str) -> list[str]:
    """`out` cut at each marker in turn: the text before the first, then one part per marker."""
    parts: list[str] = []
    rest = out
    for marker in markers:
        before, found, rest = rest.partition(marker)
        assert found, f"no {marker!r} in:\n{out}"
        parts.append(before)
    return [*parts, rest]


def listed(out: str) -> list[str]:
    """The claim IDs listed in `out`'s tables, in order, skipping wrapped lines."""
    return [cells[0] for cells in table_rows(out) if cells[0].startswith("c")]


async def test_claims_lists_proposed_claims_oldest_first_with_their_origin(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await mixed_claims(project)

    out = await review(project, "/claims\n")

    assert listed(out) == ["c3", "c4"]
    assert row(out, "c3")[1:4] == ["proposed", "beta", "0.75"]
    assert "c1 (Jane Doe) employed_by c2 (Acme Corp)" in row(out, "c3")[4]
    assert row(out, "c4")[1:4] == ["proposed", "unknown", "0.40"]
    assert "person: John Roe" in row(out, "c4")[4]


async def test_claims_filters_by_decision_and_explains_a_rejected_endpoint(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await mixed_claims(project)

    proposed = await review(project, "/claims\n")
    confirmed = await review(project, "/claims confirmed\n")
    rejected = await review(project, "/claims REJECTED\n")
    everything = await review(project, "/claims all\n")

    assert "blocked: endpoint c2 was rejected, so this relation can't be confirmed" in proposed
    assert listed(confirmed) == ["c1"]
    assert row(confirmed, "c1")[1:3] == ["confirmed", "acme"]
    assert listed(rejected) == ["c2"]
    assert listed(everything) == ["c1", "c2", "c3", "c4"]


async def test_claims_without_matches_says_so(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)

    out = await review(project, "/claims\n/claims all\n")

    assert "No proposed claims in this project." in out
    assert "No claims in this project." in out


async def test_claims_inspects_one_claim_with_evidence_endpoints_and_decision(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    claims = await mixed_claims(project)
    async with await Store.open(project) as store:
        jane = await store.get_claim(claims.jane)

    out = await review(project, "/claims c3\n/claims c1\n/claims c2\n/claims c4\n")
    _, relation, confirmed, rejected, historical = sections(
        out, "c3 (relation", "c1 (entity", "c2 (entity", "c4 (entity"
    )

    assert relation.startswith(", proposed): c1 (Jane Doe) employed_by c2 (Acme Corp)")
    assert "Origin: beta" in relation
    assert "Confidence: 0.75" in relation
    assert "Rationale: works at" in relation
    assert [str(claims.said), "acme", "analyst_input", "Jane Doe works at Acme Corp"] in (
        table_rows(relation)
    )
    assert ["End", "Refers to", "State"] in table_rows(relation)
    assert ["source", "c1 (Jane Doe)", f"confirmed as {jane.fact}"] in table_rows(relation)
    assert ["target", "c2 (Acme Corp)", "rejected"] in table_rows(relation)
    assert "Blocked: endpoint c2 was rejected, so this relation can't be confirmed." in relation
    assert "Decision: none yet" in relation

    assert ", confirmed): person: Jane Doe" in confirmed
    assert "Origin: acme" in confirmed
    assert "Decision: confirmed at " in confirmed
    assert f"fact {jane.fact}" in confirmed
    assert "Decision: rejected at " in rejected
    assert "Origin: unknown (proposed before vante recorded origins)" in historical


async def test_claims_handles_unknown_ids_and_works_without_a_lead_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    await mixed_claims(project)
    monkeypatch.delenv("VANTE_MODELS__LEAD")

    out = await review(
        project, "/claims c99\n/claims e1\n/claims maybe\n/claims c1 c2\n/claims c3\n"
    )

    assert "no lead model" in out
    assert "No claim c99. Use /claims all to list claims." in out
    assert (
        "'e1' is not a claim ID or lead ID; claim IDs look like c7, lead IDs look like l12" in out
    )
    assert "Unknown claim filter 'maybe'; use all, confirmed, rejected or a claim ID" in out
    assert "Usage: /claims [all|confirmed|rejected|<claim-id>|<lead-id>]" in out
    assert "c3 (relation, proposed): c1 (Jane Doe) employed_by c2 (Acme Corp)" in out
    assert "Blocked: endpoint c2 was rejected" in out


async def test_claims_shows_an_entity_endpoint_and_the_relation_a_confirmation_made(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    claims = await mixed_claims(project)
    async with await Store.open(project) as store:
        seed = (await store.seeds("acme"))[0].id
        jane = (await store.get_claim(claims.jane)).fact
        async with store.write() as tx:
            owns = await tx.propose_claim(
                Relation(RelationType.OWNS, claims.jane, seed),
                investigation="acme",
                confidence=0.5,
                rationale="her domain",
                evidence=[claims.said],
            )
        async with store.write() as tx:
            await tx.confirm_claim(owns.id, investigation="beta")

    out = await review(project, f"/claims {owns.id}\n")

    assert ["target", f"{seed} (example.com)", "entity"] in table_rows(out)
    assert f"· fact {jane} owns {seed}" in out


async def test_claims_by_lead_includes_decisions_and_excludes_other_origins(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        said = await tx.record_evidence(AnalystInput("acme", "Jane and John work at Acme"))
        for entity, lead in [(JANE, "l1"), (ACME_CORP, None), (HISTORICAL, "l1")]:
            await tx.propose_claim_with_outcome(
                entity,
                investigation="acme",
                confidence=0.8,
                rationale="named",
                evidence=[said],
                originating_lead=VanteId.parse(lead) if lead is not None else None,
            )
    out = await review(project, "/reject c1\n/claims l1\n/claims l99\n")
    assert listed(out) == ["c1", "c3"]
    assert "No claims from lead l99." in out


async def test_quitting_prints_a_session_summary_with_proposed_leads_and_project_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = await setup_project(tmp_path)
    await mixed_claims(project)
    await review(project, "/quit\n")
    assert capsys.readouterr().out == (
        "acme · 0 session tokens · 1 proposed lead · 2 proposed claims in the project\n"
        f"Transcript saved to {saved_transcript(project)}\n"
    )


@pytest.mark.parametrize("no_color", ["", "1"], ids=["colour", "no-color"])
async def test_the_session_summary_marks_proposals_in_colour_unless_no_color(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_color: str,
) -> None:
    project = await setup_project(tmp_path)
    await mixed_claims(project)
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NO_COLOR", no_color)
    await review(project, "/quit\n")
    out = capsys.readouterr().out
    saved = f"Transcript saved to {saved_transcript(project)}\n"
    if no_color:
        assert out == (
            "acme · 0 session tokens · 1 proposed lead · 2 proposed claims in the project\n" + saved
        )
    else:
        assert out == (
            "acme · 0 session tokens · \x1b[33m1 proposed lead\x1b[0m"
            " · \x1b[33m2 proposed claims\x1b[0m in the project\n" + saved
        )
