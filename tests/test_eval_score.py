"""The north-star eval's scoring: a run's knowledge base measured against the ground truth."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from eval_knowledge import EMAIL, LEI, OTHER_LEI, Knowledge, knowledge, named, persona

from evals.north_star.ground_truth import GroundTruth
from evals.north_star.report import RunInfo, write_reports
from evals.north_star.score import Coverage, ReportEntry, Scorecard, Status, TokenUse, score
from vante.schema import EntityType, RelationType, VanteId
from vante.store import LeadState, Relation

PERSON, ORG, DOMAIN = EntityType.PERSON, EntityType.ORGANIZATION, EntityType.DOMAIN
EMAIL_TYPE, PLATFORM, USERNAME = EntityType.EMAIL, EntityType.PLATFORM, EntityType.USERNAME


def status(coverage: tuple[Coverage, ...]) -> dict[str, Status]:
    return {c.ref: c.status for c in coverage}


async def scored(kb: Knowledge, truth: GroundTruth) -> Scorecard:
    return score(truth, await kb.seen())


async def test_nothing_found_leaves_every_entity_and_relation_missing(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        await kb.seed()
        card = await scored(kb, truth)

    assert set(status(card.entities).values()) == {Status.MISSING}
    assert set(status(card.relations).values()) == {Status.MISSING}
    # The optional IP isn't counted; the seed isn't scored at all.
    assert card.summary == {
        "entities": {"fact": 0, "confirmed": 0, "proposed": 0, "missing": 5},
        "relations": {"fact": 0, "confirmed": 0, "proposed": 0, "missing": 4},
    }
    assert f"email:{EMAIL}" not in status(card.entities)


async def test_adapter_facts_confirmed_claims_and_open_claims_are_told_apart(
    tmp_path: Path,
) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        domain = await kb.fact(named(DOMAIN, "acme.example"))
        github = await kb.fact(named(PLATFORM, "github"))
        await kb.relation(seed.id, RelationType.IN_DOMAIN, domain.id)
        await kb.relation(seed.id, RelationType.HAS_ACCOUNT_ON, github.id)
        jane = await kb.confirm(await kb.claim(named(PERSON, "Jane Doe")))
        acme = await kb.confirm(await kb.claim(named(ORG, "Acme Corp")))
        await kb.confirm(await kb.claim(Relation(RelationType.EMPLOYED_BY, jane.id, acme.id)))
        username = await kb.claim(named(USERNAME, "janedoe"))
        owns = await kb.claim(Relation(RelationType.OWNS, acme.id, domain.id))
        card = await scored(kb, truth)

    assert status(card.entities) == {
        "domain:acme.example": Status.FACT,
        "platform:github": Status.FACT,
        "username:janedoe": Status.PROPOSED,
        "person:Jane Doe": Status.CONFIRMED,
        "organization:Acme Corp": Status.CONFIRMED,
        "ip:192.0.2.10": Status.MISSING,
    }
    assert status(card.relations) == {
        f"email:{EMAIL} in_domain domain:acme.example": Status.FACT,
        f"email:{EMAIL} has_account_on platform:github": Status.FACT,
        "person:Jane Doe employed_by organization:Acme Corp": Status.CONFIRMED,
        "organization:Acme Corp owns domain:acme.example": Status.PROPOSED,
    }
    found = {c.ref: c.found for c in (*card.entities, *card.relations)}
    assert found["username:janedoe"] == (str(username.id),)
    assert found["organization:Acme Corp owns domain:acme.example"] == (str(owns.id),)
    assert found["domain:acme.example"] == (str(domain.id),)
    assert card.summary["entities"] == {"fact": 2, "confirmed": 2, "proposed": 1, "missing": 0}
    assert (card.false_facts, card.false_claims, card.false_merges) == ((), (), ())


async def test_an_adapter_finding_a_confirmed_entity_makes_it_a_fact(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        await kb.confirm(await kb.claim(named(ORG, "Acme Corp")))
        await kb.fact(named(ORG, "ACME CORP LIMITED"), identifiers=(f"lei:{LEI}",))
        card = await scored(kb, truth)

    assert status(card.entities)["organization:Acme Corp"] is Status.FACT


async def test_relations_adapters_record_about_the_persona_but_the_truth_lacks_are_false(
    tmp_path: Path,
) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        gitlab = await kb.fact(named(PLATFORM, "gitlab"))
        await kb.relation(seed.id, RelationType.HAS_ACCOUNT_ON, gitlab.id)
        # Nothing at either end is the persona's: not a finding about it.
        stranger = await kb.fact(named(EMAIL_TYPE, "someone@elsewhere.example"))
        await kb.relation(stranger.id, RelationType.HAS_ACCOUNT_ON, gitlab.id)
        card = await scored(kb, truth)

    assert card.false_facts == (
        ReportEntry(
            f"{seed.id} has_account_on {gitlab.id}",
            f"email: {EMAIL} has_account_on platform: gitlab",
        ),
    )


async def test_claims_the_truth_lacks_are_false_whatever_was_decided(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        john = await kb.claim(named(PERSON, "John Doe"))
        acme = await kb.confirm(await kb.claim(named(ORG, "Acme Corp")))
        works = await kb.claim(Relation(RelationType.EMPLOYED_BY, john.id, acme.id))
        await kb.reject(john)
        card = await scored(kb, truth)

    assert card.false_claims == (
        ReportEntry(str(john.id), "person: John Doe", "rejected"),
        ReportEntry(
            str(works.id),
            f"{john.id} (person: John Doe) employed_by {acme.id} (organization: Acme Corp)",
            "proposed",
        ),
    )


async def test_a_merge_with_a_namesake_is_a_false_merge(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        acme = await kb.fact(named(ORG, "Acme Corp"))
        namesake = await kb.fact(named(ORG, "ACME CORP LIMITED"), identifiers=(f"lei:{OTHER_LEI}",))
        merge = await kb.confirm(
            await kb.claim(Relation(RelationType.SAME_AS, acme.id, namesake.id))
        )
        card = await scored(kb, truth)

    [finding] = card.false_merges
    assert (finding.id, finding.detail) == (str(merge.id), "confirmed same_as")
    assert str(merge.id) in [f.id for f in card.false_claims]


async def test_a_merge_of_two_names_of_one_entity_is_no_false_merge(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        acme = await kb.fact(named(ORG, "Acme Corp"))
        match = await kb.fact(named(ORG, "ACME CORP LIMITED"), identifiers=(f"lei:{LEI}",))
        await kb.confirm(await kb.claim(Relation(RelationType.SAME_AS, acme.id, match.id)))
        card = await scored(kb, truth)

    assert (card.false_merges, card.false_claims) == ((), ())


async def test_an_entity_carrying_two_ground_truth_entities_identifiers_is_a_false_merge(
    tmp_path: Path,
) -> None:
    holdings = persona(
        tmp_path,
        f'seeds = ["email:{EMAIL}"]\n'
        f'[[entities]]\ntype = "organization"\nvalue = "Acme Corp"\nidentifiers = ["lei:{LEI}"]\n'
        '[[entities]]\ntype = "organization"\nvalue = "Acme Holdings"\n'
        'identifiers = ["gb-coh:07654321"]\n',
    )
    async with knowledge(tmp_path) as kb:
        both = await kb.fact(
            named(ORG, "Acme Group"), identifiers=(f"lei:{LEI}", "gb-coh:07654321")
        )
        card = await scored(kb, holdings)

    assert card.false_merges == (
        ReportEntry(
            str(both.id),
            "organization: Acme Group",
            "conflates organization:Acme Corp, organization:Acme Holdings",
        ),
    )


async def test_oracle_decisions_come_from_the_audit_log_with_the_oracle_s_reasons(
    tmp_path: Path,
) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        jane = await kb.confirm(await kb.claim(named(PERSON, "Jane Doe")))
        john = await kb.reject(await kb.claim(named(PERSON, "John Doe")))
        approved = await kb.lead(seed.id, to=(LeadState.APPROVED,))
        dismissed = await kb.lead(seed.id, to=(LeadState.DISMISSED,))
        reasons: dict[VanteId, str] = {dismissed.id: "not in the ground truth: e9"}
        card = score(truth, await kb.seen(), reasons)

    assert card.decisions == (
        ReportEntry(str(jane.id), "confirmed"),
        ReportEntry(str(john.id), "rejected", "no"),
        ReportEntry(str(approved.id), "approved"),
        ReportEntry(str(dismissed.id), "dismissed", "not in the ground truth: e9"),
    )


async def test_leads_adapters_and_tokens_are_summed_for_the_investigation(
    tmp_path: Path,
) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        await kb.lead(seed.id, to=(LeadState.APPROVED, LeadState.RUNNING, LeadState.DONE))
        await kb.lead(seed.id)
        await kb.run("crtsh", failed=(seed.id,))
        await kb.run("gleif", rate_limited=(seed.id,))
        await kb.usage("lead", (100, 20))
        await kb.usage("specialist", (50, None))
        await kb.usage("specialist", (30, 5))
        card = await scored(kb, truth)

    assert card.leads == {
        "proposed": 1,
        "approved": 0,
        "running": 0,
        "done": 1,
        "failed": 0,
        "dismissed": 0,
    }
    adapters = {a.adapter: (a.runs, a.subjects, a.failed, a.rate_limited) for a in card.adapters}
    assert adapters["crtsh"] == (1, 1, (str(seed.id),), ())
    assert adapters["gleif"] == (1, 1, (), (str(seed.id),))
    assert card.tokens == (
        TokenUse("lead", 1, 100, 20, 120, partial=False),
        TokenUse("specialist", 2, 80, 5, 85, partial=True),
        TokenUse("total", 3, 180, 25, 205, partial=True),
    )


async def test_the_report_is_written_as_json_and_markdown_into_the_project(
    tmp_path: Path,
) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        domain = await kb.fact(named(DOMAIN, "acme.example"))
        await kb.relation(seed.id, RelationType.IN_DOMAIN, domain.id)
        await kb.reject(await kb.claim(named(PERSON, "John | Doe")))
        await kb.usage("lead", (None, None))
        card = await scored(kb, truth)
    started = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    run = RunInfo(
        ground_truth="/private/persona.toml",
        started_at=started,
        finished_at=started + timedelta(minutes=42),
        models=("fake:model for lead",),
        policy="passive",
        max_depth=3,
        rounds=4,
        stopped="nothing left to decide",
    )

    json_path, markdown_path = write_reports(tmp_path, card, run)

    assert (json_path.name, markdown_path.name) == (
        "north-star-20261221T094200Z.json",
        "north-star-20261221T094200Z.md",
    )
    data = json.loads(json_path.read_text())
    assert data["run"]["finished_at"] == "2026-12-21T09:42:00+00:00"
    assert data["summary"]["relations"] == {"fact": 1, "confirmed": 0, "proposed": 0, "missing": 3}
    assert data["entities"][0] == {
        "ref": "domain:acme.example",
        "required": True,
        "status": "fact",
        "found": [str(domain.id)],
    }
    assert data["false_claims"][0]["text"] == "person: John | Doe"
    assert data["tokens"][0] == {
        "role": "lead",
        "calls": 1,
        "input": None,
        "output": None,
        "total": None,
        "partial": True,
    }
    markdown = markdown_path.read_text()
    assert "| Entities | 1 | 0 | 0 | 4 |" in markdown
    assert f"| domain:acme.example | fact | {domain.id} |" in markdown
    assert "| ip:192.0.2.10 | missing (optional) |  |" in markdown
    assert "person: John \\| Doe" in markdown
    assert "| lead | 1 | unknown | unknown | unknown |" in markdown
    assert "stopped: nothing left to decide" in markdown


async def test_merge_preserves_adapter_support_and_original_names(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        run = await kb.run()
        jane = await kb.fact(named(PERSON, "Jane Doe"), evidence=run)
        other = await kb.confirm(await kb.claim(named(PERSON, "Other Person")))
        merge = await kb.confirm(
            await kb.claim(Relation(RelationType.SAME_AS, jane.id, other.id), evidence=run)
        )
        card = await scored(kb, truth)
    assert status(card.entities)["person:Jane Doe"] is Status.FACT
    assert [f.id for f in card.false_merges] == [str(merge.id)]


async def test_merge_of_distinct_stored_people_is_false(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        jane = await kb.fact(named(PERSON, "Jane Doe"))
        other = await kb.fact(named(PERSON, "Other Person"))
        merge = await kb.confirm(await kb.claim(Relation(RelationType.SAME_AS, jane.id, other.id)))
        card = await scored(kb, truth)
    assert [f.id for f in card.false_merges] == [str(merge.id)]


async def test_confirming_a_claim_citing_the_original_run_preserves_facts(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        run = await kb.run()
        domain = named(DOMAIN, "acme.example")
        fact = await kb.fact(domain, evidence=run)
        relation = Relation(RelationType.IN_DOMAIN, seed.id, fact.id)
        async with kb.store.write() as tx:
            await tx.upsert_relation(relation, evidence=run)
        await kb.confirm(await kb.claim(domain, evidence=run))
        await kb.confirm(await kb.claim(relation, evidence=run))
        card = await scored(kb, truth)
    assert status(card.entities)["domain:acme.example"] is Status.FACT
    assert status(card.relations)[f"email:{EMAIL} in_domain domain:acme.example"] is Status.FACT


async def test_merge_remembers_the_registry_identifier_of_the_redirect(tmp_path: Path) -> None:
    truth = persona(tmp_path)
    async with knowledge(tmp_path) as kb:
        acme = await kb.fact(named(ORG, "Acme Corp"))
        registry = await kb.fact(named(ORG, "Unlisted alias"), identifiers=(f"lei:{LEI}",))
        await kb.confirm(await kb.claim(Relation(RelationType.SAME_AS, acme.id, registry.id)))
        seen = await kb.seen()
    for observation in (seen, replace(seen, audit=())):
        card = score(truth, observation)
        assert not card.false_merges
        assert not card.false_claims
