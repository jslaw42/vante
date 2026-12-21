import asyncio
import re
import shutil
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import override

import pytest
from fake_containers import FakeContainerCli
from typer.testing import CliRunner

from vante import cli
from vante.blackboard import Blackboard
from vante.cli import app
from vante.config import Config, load_config
from vante.project import new_investigation
from vante.schema import Entity, EntityType, IdKind, Scope, VanteId
from vante.store import (
    Actor,
    AnalystInput,
    Evidence,
    Investigation,
    Lead,
    LeadState,
    Store,
    StoredEntity,
    Transaction,
)

runner = CliRunner()

SUBFINDER = (
    "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:"
    "607cf26766c1dad7d09111613cc2af0da5ae3f865a0394cd0f4143845a55277d"
)
"""The subfinder image the shipped images.lock pins, by digest."""


@pytest.fixture(autouse=True)
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    """A container CLI that never runs Docker; every pinned image is pulled."""
    fake = FakeContainerCli()
    monkeypatch.setattr(cli, "container_cli", lambda: fake)
    return fake


_COMMENTED_SETTING = re.compile(r"^# (\[[a-z_.]+\]|[a-z_]+ = .+)$", re.MULTILINE)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


def read_store[T](project: Path, read: Callable[[Store], Awaitable[T]]) -> T:
    async def run() -> T:
        async with await Store.open(project) as store:
            return await read(store)

    return asyncio.run(run())


def seeds(project: Path, investigation: str) -> list[StoredEntity]:
    return read_store(project, lambda store: store.seeds(investigation))


def test_inv_new_creates_the_investigation_directory(project: Path, tmp_path: Path) -> None:
    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 0, result.output
    investigation = project / "investigations" / "acme"
    assert (investigation / "reports").is_dir()
    assert (investigation / "notes").is_dir()
    config = load_config(
        project_dir=project,
        investigation_dir=investigation,
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )
    assert config == Config()
    assert str(investigation) in result.output


def test_the_commented_out_settings_in_the_investigation_config_are_valid(
    project: Path, tmp_path: Path
) -> None:
    runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])
    investigation = project / "investigations" / "acme"
    config_file = investigation / "vante.toml"
    text = config_file.read_text(encoding="utf-8")
    config_file.write_text(_COMMENTED_SETTING.sub(r"\1", text), encoding="utf-8")

    config = load_config(
        project_dir=project,
        investigation_dir=investigation,
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )

    assert config.egress.profile == "direct"
    assert config.adapters["subfinder"].limits.timeout is not None


def test_inv_new_registers_the_investigation_in_the_store(project: Path) -> None:
    runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    snapshot = read_store(project, Store.snapshot)

    assert [i.name for i in snapshot.investigations] == ["acme"]
    assert all(isinstance(i, Investigation) for i in snapshot.investigations)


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


def test_inv_new_finds_the_project_from_a_subdirectory(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deeper = project / "scratch" / "deeper"
    deeper.mkdir(parents=True)
    monkeypatch.chdir(deeper)

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 0, result.output
    assert (project / "investigations" / "acme" / "vante.toml").is_file()
    assert not (deeper / "investigations").exists()


def test_inv_new_outside_a_project_says_to_run_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 1
    assert "vante init" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_a_seed_splits_at_the_first_colon(project: Path) -> None:
    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "account:GitHub:12345"])

    assert result.exit_code == 0, result.output
    (account,) = seeds(project, "acme")
    assert account.type is EntityType.ACCOUNT
    assert account.normalized_key == "github:12345"
    assert "e1  account  github:12345\n" in result.output


def assert_nothing_created(project: Path) -> None:
    snapshot = read_store(project, Store.snapshot)
    assert snapshot.investigations == []
    assert snapshot.entities == []
    assert snapshot.evidence == []
    investigations = project / "investigations"
    assert not investigations.exists() or list(investigations.iterdir()) == []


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


@pytest.mark.parametrize(
    "name", ["Acme", "-acme", "acme_breach", "acme breach", "../acme", "", "a" * 65]
)
def test_a_name_that_is_not_a_slug_is_refused_and_nothing_is_created(
    project: Path, name: str
) -> None:
    result = runner.invoke(app, ["inv", "new", "--seed", "domain:example.com", "--", name])

    assert result.exit_code == 1
    assert "invalid investigation name" in result.stderr
    assert_nothing_created(project)


def test_a_slug_of_the_maximum_length_is_accepted(project: Path) -> None:
    result = runner.invoke(app, ["inv", "new", "a" * 64])

    assert result.exit_code == 0, result.output


def test_a_duplicate_name_is_refused(project: Path) -> None:
    runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "email:jane@example.com"])

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert [s.type for s in seeds(project, "acme")] == [EntityType.DOMAIN]


def test_a_name_already_registered_in_the_store_is_refused_without_a_directory(
    project: Path,
) -> None:
    runner.invoke(app, ["inv", "new", "acme"])
    shutil.rmtree(project / "investigations" / "acme")

    result = runner.invoke(app, ["inv", "new", "acme"])

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert not (project / "investigations" / "acme").exists()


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
            claim = await tx.propose_claim(
                Entity(type=EntityType.PERSON, value="Jane Doe"),
                investigation="chat",
                confidence=0.8,
                rationale="the analyst said so",
                evidence=[evidence],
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


def test_a_store_from_a_newer_vante_is_reported_and_nothing_is_created(project: Path) -> None:
    # Stand-in for a database a newer vante migrated further than this one knows.
    with sqlite3.connect(project / "vante.db") as conn:
        conn.execute("PRAGMA user_version = 9999")
    conn.close()

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 1
    assert "upgrade vante" in result.stderr
    assert not (project / "investigations" / "acme").exists()


def test_inv_new_from_inside_an_investigation_uses_the_project(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert runner.invoke(app, ["inv", "new", "acme"]).exit_code == 0
    monkeypatch.chdir(project / "investigations" / "acme" / "notes")

    result = runner.invoke(app, ["inv", "new", "beta"])

    assert result.exit_code == 0, result.output
    assert (project / "investigations" / "beta").is_dir()
    assert not (project / "investigations" / "acme" / "vante.db").exists()


def test_a_name_ending_in_a_hyphen_is_refused(project: Path) -> None:
    result = runner.invoke(app, ["inv", "new", "acme-"])

    assert result.exit_code == 1
    assert not (project / "investigations" / "acme-").exists()


def test_a_filesystem_error_is_reported_without_a_traceback(project: Path) -> None:
    investigations = project / "investigations"
    investigations.mkdir()
    investigations.chmod(0o500)
    try:
        result = runner.invoke(app, ["inv", "new", "acme"])
    finally:
        investigations.chmod(0o700)

    assert result.exit_code == 1
    assert result.stderr.startswith("error: ")
    assert not isinstance(result.exception, OSError)


def test_inv_new_purpose_stores_and_audits_purpose_and_seeds(project: Path) -> None:
    result = runner.invoke(
        app,
        [
            "inv",
            "new",
            "acme",
            "--purpose",
            "Assess acme.com external footprint",
            "--seed",
            "domain:Example.COM",
            "--seed",
            "email:jane@acme.com",
        ],
    )

    assert result.exit_code == 0, result.output
    inv = read_store(project, lambda s: s.get_investigation("acme"))
    assert inv.purpose == "Assess acme.com external footprint"

    stored_seeds = seeds(project, "acme")
    entries = read_store(project, lambda s: s.audit_log("acme"))
    assert len(entries) == 5

    created, first_seed, second_seed, *proposed = entries
    assert created.actor is Actor.ANALYST
    assert created.action == "investigation_created"
    assert created.subject is None
    assert created.details == {"purpose": "Assess acme.com external footprint"}

    assert first_seed.actor is Actor.ANALYST
    assert first_seed.action == "seed_added"
    assert first_seed.subject == stored_seeds[0].id
    assert first_seed.details["type"] == "domain"
    assert first_seed.details["seed"] == "domain:Example.COM"

    assert second_seed.actor is Actor.ANALYST
    assert second_seed.action == "seed_added"
    assert second_seed.subject == stored_seeds[1].id
    assert second_seed.details["type"] == "email"
    assert second_seed.details["seed"] == "email:jane@acme.com"

    assert [(entry.actor, entry.action) for entry in proposed] == [
        (Actor.BLACKBOARD, "lead_proposed"),
        (Actor.BLACKBOARD, "lead_proposed"),
    ]


def test_inv_new_without_purpose_stores_empty_purpose_and_audits_creation(project: Path) -> None:
    result = runner.invoke(app, ["inv", "new", "acme"])

    assert result.exit_code == 0, result.output
    inv = read_store(project, lambda s: s.get_investigation("acme"))
    assert inv.purpose == ""

    [entry] = read_store(project, lambda s: s.audit_log("acme"))
    assert entry.actor is Actor.ANALYST
    assert entry.action == "investigation_created"
    assert entry.subject is None
    assert entry.details == {"purpose": ""}


def leads(project: Path, investigation: str) -> list[Lead]:
    return read_store(project, lambda store: store.list_leads(investigation))


def test_inv_new_proposes_a_lead_per_specialist_for_the_seeds_it_accepts(project: Path) -> None:
    result = runner.invoke(
        app, ["inv", "new", "acme", "--seed", "domain:example.com", "--seed", "email:j@x.com"]
    )

    assert result.exit_code == 0, result.output
    assert result.output.endswith(
        "Proposed leads:\n"
        "l1  email-recon   proposed  1 Email from new seeds\n"
        "l2  infra-mapper  proposed  1 Domain from new seeds\n"
    )
    recon, mapper = leads(project, "acme")
    assert (recon.specialist, recon.subjects) == ("email-recon", (VanteId(IdKind.ENTITY, 2),))
    assert (mapper.specialist, mapper.subjects) == ("infra-mapper", (VanteId(IdKind.ENTITY, 1),))
    for lead in (recon, mapper):
        assert lead.depth == 0
        assert lead.scope is Scope.PASSIVE
        assert lead.proposed_by is Actor.BLACKBOARD
        assert lead.state is LeadState.PROPOSED
    log = read_store(project, lambda store: store.audit_log("acme"))
    assert [(e.actor, e.action) for e in log] == [
        (Actor.ANALYST, "investigation_created"),
        (Actor.ANALYST, "seed_added"),
        (Actor.ANALYST, "seed_added"),
        (Actor.BLACKBOARD, "lead_proposed"),
        (Actor.BLACKBOARD, "lead_proposed"),
    ]


def test_inv_new_proposes_for_a_specialist_whose_only_image_isnt_pulled(
    project: Path,
    tmp_path: Path,
    containers: FakeContainerCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    specialists = tmp_path / "specialists"
    specialists.mkdir()
    (specialists / "finder.md").write_text(
        '+++\nname = "finder"\ndescription = "Finds subdomains"\naccepts = ["domain"]\n'
        'adapters = ["subfinder"]\n+++\nRun subfinder and report.\n'
    )
    monkeypatch.setattr(cli, "specialists_dir", lambda: specialists)
    containers.missing_images.add(SUBFINDER)

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 0, result.output
    assert [lead.specialist for lead in leads(project, "acme")] == ["finder"]
    assert containers.pulls == []


def test_inv_new_proposes_for_a_seed_the_project_already_knew(project: Path) -> None:
    runner.invoke(app, ["inv", "new", "first", "--seed", "domain:example.com"])

    result = runner.invoke(app, ["inv", "new", "second", "--seed", "domain:example.com"])

    assert result.exit_code == 0, result.output
    assert [lead.subjects for lead in leads(project, "second")] == [(VanteId(IdKind.ENTITY, 1),)]


def test_under_a_passive_project_policy_the_seed_lead_is_auto_approved(project: Path) -> None:
    (project / "vante.toml").write_text('auto_approve = "passive"\n')

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 0, result.output
    assert "l1  infra-mapper  approved  1 Domain from new seeds\n" in result.output
    log = read_store(project, lambda store: store.audit_log("acme"))
    assert [(e.actor, e.action) for e in log][-2:] == [
        (Actor.BLACKBOARD, "lead_proposed"),
        (Actor.AUTO_APPROVE, "lead_approved"),
    ]


def test_inv_new_proposes_nothing_for_disabled_specialists(project: Path) -> None:
    (project / "vante.toml").write_text("specialists = []\n")

    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])

    assert result.exit_code == 0, result.output
    assert "Proposed leads" not in result.output
    assert leads(project, "acme") == []


def test_inv_new_without_seeds_doesnt_ask_the_container_cli(
    project: Path, containers: FakeContainerCli
) -> None:
    result = runner.invoke(app, ["inv", "new", "acme"])

    assert result.exit_code == 0, result.output
    assert containers.log == []


@pytest.mark.parametrize("name", ["Not A Name", "acme"])
def test_inv_new_with_seeds_checks_the_name_before_asking_the_container_cli(
    project: Path, containers: FakeContainerCli, name: str
) -> None:
    assert runner.invoke(app, ["inv", "new", "acme"]).exit_code == 0

    result = runner.invoke(app, ["inv", "new", name, "--seed", "domain:example.com"])

    assert result.exit_code != 0
    assert containers.log == []


def test_a_failing_proposal_rolls_back_the_seed_its_evidence_and_audit(project: Path) -> None:
    class Failing(Blackboard):
        @override
        async def propose_for_seeds(
            self, tx: Transaction, investigation: str, seeds: Sequence[StoredEntity]
        ) -> list[Lead]:
            raise RuntimeError("the blackboard broke")

    async def board() -> Blackboard:
        return Failing(specialists=(), policy=Config().auto_approve, max_depth=2)

    with pytest.raises(RuntimeError, match="the blackboard broke"):
        asyncio.run(new_investigation(project, "acme", ["domain:example.com"], blackboard=board))

    assert_nothing_created(project)
    assert read_store(project, lambda s: s.audit_log()) == []
