"""The seeds `vante inv new` takes, and the ones it refuses."""

from pathlib import Path

import pytest
from cli_support import runner
from inv_support import assert_nothing_created, leads, read_store, seeds

from vante.cli import app
from vante.schema import Entity, EntityType, VanteId
from vante.store import AnalystInput, Evidence, NewClaim, Store

pytestmark = pytest.mark.usefixtures("containers")
"""`inv new` asks the container CLI which specialists can propose: a fake answers."""


def test_each_seed_is_stored_normalized_with_analyst_input_evidence(project: Path) -> None:
    result = runner.invoke(
        app,
        ["inv", "new", "acme", "--seed", "domain:Example.COM.", "--seed", "email:Jane@ACME.com"],
    )

    assert result.exit_code == 0, result.output
    stored = seeds(project, "acme")
    assert [(s.type, s.normalized_key) for s in stored] == [
        (EntityType.DOMAIN, "example.com"),
        (EntityType.EMAIL, "jane@acme.com"),
    ]
    for entity in stored:
        (evidence_id,) = entity.evidence
        evidence: Evidence = read_store(project, lambda s, e=evidence_id: s.get_evidence(e))
        assert evidence.kind == "analyst_input"
        assert isinstance(evidence.record, AnalystInput)
        assert evidence.record.investigation == "acme"


def test_inv_new_prints_each_seed_with_its_id_type_and_normalized_value(project: Path) -> None:
    result = runner.invoke(
        app,
        ["inv", "new", "acme", "--seed", "domain:Example.COM", "--seed", "person:Jane Doe"],
    )

    assert result.exit_code == 0, result.output
    assert "e1  domain  example.com\n" in result.output
    assert "e2  person  Jane Doe\n" in result.output


def test_a_seed_splits_at_the_first_colon(project: Path) -> None:
    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "account:GitHub:12345"])

    assert result.exit_code == 0, result.output
    (account,) = seeds(project, "acme")
    assert account.type is EntityType.ACCOUNT
    assert account.normalized_key == "github:12345"
    assert "e1  account  github:12345\n" in result.output


@pytest.mark.parametrize(
    ("seed", "message"),
    [
        ("example.com", "write it as type:value"),
        ("domain:", "write it as type:value"),
        ("dom:example.com", "unknown entity type 'dom'"),
        ("email:not-an-email", "invalid seed 'email:not-an-email'"),
        ("ip:999.1.1.1", "invalid seed 'ip:999.1.1.1'"),
    ],
)
def test_a_bad_seed_is_refused_and_nothing_is_created(
    project: Path, seed: str, message: str
) -> None:
    result = runner.invoke(
        app, ["inv", "new", "acme", "--seed", "domain:example.com", "--seed", seed]
    )

    assert result.exit_code == 1
    assert message in result.stderr
    assert_nothing_created(project)


def test_every_bad_seed_is_reported_at_once(project: Path) -> None:
    result = runner.invoke(
        app, ["inv", "new", "acme", "--seed", "dom:a.com", "--seed", "email:nope"]
    )

    assert result.exit_code == 1
    assert "'dom:a.com'" in result.stderr
    assert "'email:nope'" in result.stderr


def test_a_seed_already_in_the_project_gets_new_evidence_and_seeds_the_new_investigation(
    project: Path,
) -> None:
    runner.invoke(app, ["inv", "new", "first", "--seed", "domain:example.com"])
    (known,) = seeds(project, "first")

    result = runner.invoke(app, ["inv", "new", "second", "--seed", "domain:EXAMPLE.com"])

    assert result.exit_code == 0, result.output
    (seed,) = seeds(project, "second")
    assert seed.id == known.id
    assert len(seed.evidence) == 2
    newest = read_store(project, lambda s: s.get_evidence(seed.evidence[-1]))
    assert isinstance(newest.record, AnalystInput)
    assert newest.record.investigation == "second"
    assert seeds(project, "first") == [seed]


def test_the_same_seed_given_twice_is_listed_once(project: Path) -> None:
    result = runner.invoke(
        app, ["inv", "new", "acme", "--seed", "domain:example.com", "--seed", "domain:Example.com"]
    )

    assert result.exit_code == 0, result.output
    (seed,) = seeds(project, "acme")
    assert len(seed.evidence) == 1  # a repeat adds no evidence
    entries = read_store(project, lambda s: s.audit_log("acme"))
    assert [entry.subject for entry in entries if entry.action == "seed_added"] == [seed.id]
    assert result.output.count("example.com\n") == 1


def test_a_confirmed_entity_id_seeds_a_second_investigation_independently(
    project: Path,
) -> None:
    runner.invoke(app, ["inv", "new", "first", "--seed", "domain:example.com"])
    (known,) = seeds(project, "first")

    result = runner.invoke(
        app, ["inv", "new", "second", "--seed", "e1", "--seed", "domain:EXAMPLE.com"]
    )

    assert result.exit_code == 0, result.output
    (seed,) = seeds(project, "second")
    assert seed.id == known.id
    assert len(seed.evidence) == 2
    newest = read_store(project, lambda s: s.get_evidence(seed.evidence[-1]))
    assert isinstance(newest.record, AnalystInput)
    assert newest.record.investigation == "second"
    assert "e1" in newest.record.description
    entries = read_store(project, lambda s: s.audit_log("second"))
    assert [e.details["seed"] for e in entries if e.action == "seed_added"] == ["e1"]
    assert [lead.subjects for lead in leads(project, "second")] == [(known.id,)]
    assert len(leads(project, "first")) == 1


@pytest.mark.parametrize(
    ("seed", "message"),
    [
        ("e9", "no entity e9"),
        ("v1", "v1 is not an entity ID"),
        ("l1", "l1 is not an entity ID"),
        ("c9", "no claim c9"),
    ],
)
def test_a_seed_id_that_names_no_entity_is_refused_and_nothing_is_created(
    project: Path, seed: str, message: str
) -> None:
    result = runner.invoke(
        app, ["inv", "new", "acme", "--seed", "domain:example.com", "--seed", seed]
    )

    assert result.exit_code == 1
    assert message in result.stderr
    assert_nothing_created(project)


def _claim(project: Path, *, decide: str | None) -> VanteId:
    async def run(store: Store) -> VanteId:
        async with store.write() as tx:
            await tx.add_investigation("chat")
            evidence = await tx.record_evidence(AnalystInput("chat", "Jane Doe works at Acme"))
            jane = Entity(type=EntityType.PERSON, value="Jane Doe")
            claim = await tx.propose_claim(
                NewClaim(jane, 0.8, "the analyst said so", [evidence]), investigation="chat"
            )
            if decide == "reject":
                await tx.reject_claim(claim.id, investigation="chat")
            elif decide == "confirm":
                await tx.confirm_claim(claim.id, investigation="chat")
        return claim.id

    return read_store(project, run)


@pytest.mark.parametrize(
    ("decide", "message"),
    [
        (None, "c1 is still proposed"),
        ("reject", "c1 was rejected"),
        ("confirm", "c1 was confirmed as e1; seed e1"),
    ],
)
def test_a_claim_id_is_refused_as_a_seed_with_what_to_do_instead(
    project: Path, decide: str | None, message: str
) -> None:
    claim = _claim(project, decide=decide)
    evidence_before = read_store(project, Store.list_evidence)

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", str(claim)])

    assert result.exit_code == 1
    assert message in result.stderr
    assert read_store(project, Store.list_evidence) == evidence_before
    assert not (project / "investigations" / "acme").exists()
