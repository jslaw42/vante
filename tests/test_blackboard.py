"""The blackboard's lead proposals and the auto-approve policy (ADR-0022, ADR-0023, ADR-0027)."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override

import pytest
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_scope import per_host_reader

from vante.adapters.base import AdapterManifest, InputEntity
from vante.adapters.dns import DnsAdapter
from vante.adapters.registry import Registry, load_registry
from vante.blackboard import (
    Blackboard,
    finish_lead,
    load_blackboard,
    propose_lead,
    scope_refusal,
)
from vante.config import AutoApprovePolicy, BlackboardSettings, Config
from vante.container_runner import Completed
from vante.ingest import AdapterRunMetadata, AdapterRunSummary, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    AdapterScope,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    Scope,
    VanteId,
)
from vante.specialists import Specialist, bundled_specialists
from vante.store import Actor, AnalystInput, Lead, LeadState, Store, StoredEntity, Transaction

pytestmark = pytest.mark.usefixtures("registry_specialists")

INVESTIGATION = "acme"
REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32


def fixture_registry() -> Registry:
    """Native adapters and a pinned subfinder."""
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )


def specialist(name: str, *adapters: str) -> Specialist:
    """A specialist that accepts Domains and may use `adapters`."""
    return Specialist(
        name=name,
        description=f"{name} specialist",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=adapters,
        prompt=f"Run {', '.join(adapters)} and report.",
    )


async def blackboard(
    *,
    policy: AutoApprovePolicy = AutoApprovePolicy.OFF,
    allow_active: bool = False,
    max_depth: int = 2,
    specialists: tuple[str, ...] | None = None,
    catalog: dict[str, Specialist] | None = None,
    registry: Registry | None = None,
    containers: FakeContainerCli | None = None,
) -> Blackboard:
    """The blackboard over `catalog` (default: the built-in specialists) and `registry`."""
    config = Config(
        auto_approve=policy,
        allow_active=allow_active,
        blackboard=BlackboardSettings(max_depth=max_depth),
        specialists=specialists,
    )
    cli = FakeContainerCli() if containers is None else containers
    return await load_blackboard(
        config,
        fixture_registry() if registry is None else registry,
        cli,
        specialists=catalog,
        env={},
        uid=1000,
    )


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


async def add_seed(store: Store, value: str) -> VanteId:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, f"seed {value}"))
        stored = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value=value), evidence=evidence
        )
        await tx.add_seed(INVESTIGATION, stored.id)
    return stored.id


async def test_under_off_a_proposed_lead_waits_for_the_analyst(store: Store) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[subject],
            rationale="map it",
            scope=Scope.PASSIVE,
            proposed_by=Actor.LEAD_AGENT,
            depth=0,
            policy=AutoApprovePolicy.OFF,
        )

    assert lead.state is LeadState.PROPOSED
    actions = [(e.actor, e.action) for e in await store.audit_log(INVESTIGATION)]
    assert actions == [(Actor.LEAD_AGENT, "lead_proposed")]


@pytest.mark.parametrize("proposed_by", [Actor.BLACKBOARD, Actor.LEAD_AGENT, Actor.ANALYST])
async def test_under_passive_only_a_passive_blackboard_lead_is_auto_approved(
    store: Store, proposed_by: Actor
) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[subject],
            rationale="map it",
            scope=Scope.PASSIVE,
            proposed_by=proposed_by,
            depth=0,
            policy=AutoApprovePolicy.PASSIVE,
        )

    log = await store.audit_log(INVESTIGATION)
    if proposed_by is not Actor.BLACKBOARD:
        assert lead.state is LeadState.PROPOSED
        assert [e.action for e in log] == ["lead_proposed"]
        return
    assert lead.state is LeadState.APPROVED
    assert [(e.actor, e.action, e.subject) for e in log] == [
        (proposed_by, "lead_proposed", lead.id),
        (Actor.AUTO_APPROVE, "lead_approved", lead.id),
    ]
    assert log[1].details["policy"] == "passive"


async def test_under_passive_an_active_lead_waits_for_the_analyst(store: Store) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[subject],
            rationale="scan it",
            scope=Scope.ACTIVE,
            proposed_by=Actor.LEAD_AGENT,
            depth=0,
            policy=AutoApprovePolicy.PASSIVE,
        )

    assert lead.state is LeadState.PROPOSED


async def add_seeds(store: Store, *seeds: Entity) -> list[StoredEntity]:
    """Seeds added to the investigation in one batch, as `vante inv new` adds them."""
    added = []
    async with store.write() as tx:
        for seed in seeds:
            evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, f"seed {seed.value}"))
            stored = await tx.upsert_entity(seed, evidence=evidence)
            await tx.add_seed(INVESTIGATION, stored.id)
            added.append(stored)
    return added


def domain(value: str) -> Entity:
    return Entity(type=EntityType.DOMAIN, value=value)


async def test_a_seed_batch_proposes_one_lead_per_specialist_with_the_seeds_it_accepts(
    store: Store,
) -> None:
    seeds = await add_seeds(
        store,
        domain("example.com"),
        Entity(type=EntityType.EMAIL, value="jane@example.com"),
        domain("example.org"),
    )
    board = await blackboard()

    async with store.write() as tx:
        proposed = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert [(lead.specialist, lead.subjects) for lead in proposed] == [
        ("infra-mapper", (seeds[0].id, seeds[2].id))
    ]
    lead = proposed[0]
    assert lead.proposed_by is Actor.BLACKBOARD
    assert lead.depth == 0
    assert lead.scope is Scope.PASSIVE
    assert lead.state is LeadState.PROPOSED
    assert lead.rationale == "2 Domains from new seeds"
    assert await store.list_leads(INVESTIGATION) == proposed


async def test_a_specialist_whose_only_image_isnt_pulled_is_still_proposed_for(
    store: Store,
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        catalog={"finder": specialist("finder", "subfinder")},
        containers=FakeContainerCli(missing_images={SUBFINDER}),
    )

    async with store.write() as tx:
        proposed = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert [lead.specialist for lead in proposed] == ["finder"]


def active_subfinder_registry(tmp_path: Path) -> Registry:
    """The fixture registry, but with subfinder active instead of passive."""
    adapters_dir = tmp_path / "adapters"
    (adapters_dir / "subfinder").mkdir(parents=True)
    manifest = (REGISTRY_FIXTURES / "adapters" / "subfinder" / "manifest.toml").read_text()
    (adapters_dir / "subfinder" / "manifest.toml").write_text(
        manifest.replace('scope = "passive"', 'scope = "active"')
    )
    return load_registry(adapters_dir=adapters_dir, lock=REGISTRY_FIXTURES / "images.lock")


async def test_under_passive_an_active_investigation_keeps_the_active_lead_for_review(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        policy=AutoApprovePolicy.PASSIVE,
        allow_active=True,
        catalog={"mapper": specialist("mapper", "dns", "subfinder")},
        registry=active_subfinder_registry(tmp_path),
        containers=FakeContainerCli(not_installed=True),
    )

    async with store.write() as tx:
        (lead,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert lead.scope is Scope.ACTIVE
    assert lead.state is LeadState.PROPOSED


async def test_a_disabled_specialist_gets_no_proposals(store: Store) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(specialists=())

    async with store.write() as tx:
        proposed = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert proposed == []
    assert await store.list_leads(INVESTIGATION) == []


async def test_seeds_no_specialist_accepts_propose_nothing(store: Store) -> None:
    seeds = await add_seeds(store, Entity(type=EntityType.EMAIL, value="jane@example.com"))
    board = await blackboard()

    async with store.write() as tx:
        assert await board.propose_for_seeds(tx, INVESTIGATION, seeds) == []


async def test_under_passive_the_blackboards_lead_is_approved_with_an_audit_entry(
    store: Store,
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(policy=AutoApprovePolicy.PASSIVE)

    async with store.write() as tx:
        (lead,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert lead.state is LeadState.APPROVED
    actions = [(e.actor, e.action) for e in await store.audit_log(INVESTIGATION)]
    assert actions == [
        (Actor.BLACKBOARD, "lead_proposed"),
        (Actor.AUTO_APPROVE, "lead_approved"),
    ]


async def test_a_subject_already_in_a_lead_of_the_specialist_is_never_proposed_again(
    store: Store,
) -> None:
    seeds = await add_seeds(store, domain("example.com"), domain("example.org"))
    board = await blackboard()
    async with store.write() as tx:
        (first,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)
        await tx.transition_lead(first.id, LeadState.DISMISSED, actor=Actor.ANALYST)

    async with store.write() as tx:
        again = await board.propose_for_seeds(tx, INVESTIGATION, list(reversed(seeds)))
        only_one = await board.propose_for_seeds(tx, INVESTIGATION, seeds[:1])

    assert again == []
    assert only_one == []
    assert [lead.state for lead in await store.list_leads(INVESTIGATION)] == [LeadState.DISMISSED]


async def test_a_proposal_leaves_out_subjects_of_the_specialists_earlier_leads(
    store: Store,
) -> None:
    seeds = await add_seeds(store, domain("example.com"), domain("example.org"))
    board = await blackboard()
    async with store.write() as tx:
        await board.propose_for_seeds(tx, INVESTIGATION, seeds[:1])

    async with store.write() as tx:
        (lead,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert lead.subjects == (seeds[1].id,)
    assert lead.rationale == "1 Domain from new seeds"


async def test_a_lead_in_another_investigation_doesnt_block_a_proposal(store: Store) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        await tx.create_lead(
            "other",
            specialist="infra-mapper",
            subjects=[seeds[0].id],
            rationale="elsewhere",
            proposed_by=Actor.ANALYST,
        )
    board = await blackboard()

    async with store.write() as tx:
        proposed = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert len(proposed) == 1


STARTED = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def manifest(name: str) -> AdapterManifest:
    return AdapterManifest(
        name=name,
        version="1.0.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.IP}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(minutes=1),
        proxy=True,
        required_keys=frozenset(),
    )


async def run_adapter_output(
    store: Store, tmp_path: Path, adapter: str, inputs: list[StoredEntity], *found: Entity
) -> AdapterRunSummary:
    """Ingest an adapter run's output that found `found`, as `vante.runner` would."""
    records: list[ContractRecord] = [
        HeaderRecord(
            contract_version=CONTRACT_VERSION, adapter=AdapterInfo(name=adapter, version="1.0.0")
        )
    ]
    records += [
        EntityRecord(ref=f"r{n}", type=entity.type, value=entity.value)
        for n, entity in enumerate(found)
    ]
    run = AdapterRunMetadata(
        manifest=manifest(adapter),
        inputs=[InputEntity(id=e.id, type=e.type, value=e.value) for e in inputs],
        investigation=INVESTIGATION,
        started_at=STARTED,
        ended_at=STARTED + timedelta(seconds=1),
        command=f"{adapter} on {', '.join(e.value for e in inputs)}",
        egress="direct",
        endpoint=None,
        image_digest=None,
        exit_status=0,
    )
    artifact_dir = tmp_path / "artifacts-run"
    artifact_dir.mkdir(exist_ok=True)
    return await ingest(store, run, records, artifact_dir=artifact_dir)


async def run_in_lead(
    store: Store, tmp_path: Path, lead: Lead, adapter: str, *found: Entity
) -> AdapterRunSummary:
    """An adapter run of `lead`'s specialist on the lead's subjects, linked to the lead."""
    subjects = [await store.get_entity(s) for s in lead.subjects]
    summary = await run_adapter_output(store, tmp_path, adapter, subjects, *found)
    async with store.write() as tx:
        await tx.add_lead_run(lead.id, summary.evidence)
    return summary


async def running_lead(store: Store, subjects: list[StoredEntity], *, depth: int = 0) -> Lead:
    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[s.id for s in subjects],
            rationale="map it",
            proposed_by=Actor.ANALYST,
            depth=depth,
        )
        await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
        return await tx.transition_lead(lead.id, LeadState.RUNNING, actor=Actor.SYSTEM)


def ip(value: str) -> Entity:
    return Entity(type=EntityType.IP, value=value)


async def test_a_finished_lead_proposes_one_lead_for_its_new_domains_and_ips(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    hosts = [domain(f"host{n}.example.com") for n in range(200)]
    subfinder = await run_in_lead(store, tmp_path, lead, "subfinder", *hosts)
    dns = await run_in_lead(store, tmp_path, lead, "dns", ip("192.0.2.1"), ip("192.0.2.2"))
    assert [lead.id for lead in await store.list_leads(INVESTIGATION)] == [lead.id]

    finished = await finish_lead(store, lead.id, await blackboard(), report="Found 200 hosts.")

    assert finished.lead.state is LeadState.DONE
    assert finished.lead.result_summary == "Found 200 hosts."
    (proposal,) = finished.proposals
    assert proposal.specialist == "infra-mapper"
    assert proposal.subjects == subfinder.new_entities + dns.new_entities
    assert len(proposal.subjects) == 202
    assert proposal.depth == 1
    assert proposal.proposed_by is Actor.BLACKBOARD
    assert proposal.rationale == f"200 new Domains and 2 new IPs from lead {lead.id}"
    assert await store.list_leads(INVESTIGATION) == [finished.lead, proposal]


async def test_a_failed_lead_proposes_for_what_it_found_before_failing(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    await run_in_lead(store, tmp_path, lead, "subfinder", domain("www.example.com"))

    finished = await finish_lead(store, lead.id, await blackboard(), error="step limit reached")

    assert finished.lead.state is LeadState.FAILED
    assert finished.lead.error == "step limit reached"
    assert [p.rationale for p in finished.proposals] == [f"1 new Domain from lead {lead.id}"]


async def retry(store: Store, lead: Lead) -> None:
    """Approve a failed lead again and start it, as the analyst and the dispatcher would."""
    async with store.write() as tx:
        await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(lead.id, LeadState.RUNNING, actor=Actor.SYSTEM)


async def test_a_retried_failed_lead_proposes_only_what_its_failed_attempt_didnt(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    first = await run_in_lead(store, tmp_path, lead, "subfinder", domain("a.example.com"))
    failed = await finish_lead(store, lead.id, await blackboard(), error="step limit reached")
    await retry(store, lead)
    second = await run_in_lead(store, tmp_path, lead, "subfinder", domain("b.example.com"))

    done = await finish_lead(store, lead.id, await blackboard(), report="done")

    assert [p.subjects for p in failed.proposals] == [first.new_entities]
    assert [p.subjects for p in done.proposals] == [second.new_entities]
    assert [p.rationale for p in done.proposals] == [f"1 new Domain from lead {lead.id}"]


async def test_a_retried_lead_that_found_nothing_more_proposes_nothing(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    await run_in_lead(store, tmp_path, lead, "subfinder", domain("a.example.com"))
    await finish_lead(store, lead.id, await blackboard(), error="step limit reached")
    await retry(store, lead)

    done = await finish_lead(store, lead.id, await blackboard(), report="done")

    assert done.proposals == ()
    assert len(await store.list_leads(INVESTIGATION)) == 2


async def test_a_lead_interrupted_after_its_run_proposes_those_domains_when_it_finishes(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    first = await run_in_lead(store, tmp_path, lead, "subfinder", domain("www.example.com"))
    async with store.write() as tx:  # the session ended: back to approved, then run again
        await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.SYSTEM)
        await tx.transition_lead(lead.id, LeadState.RUNNING, actor=Actor.SYSTEM)
    again = await run_in_lead(store, tmp_path, lead, "subfinder", domain("www.example.com"))
    assert again.new_entities == ()

    finished = await finish_lead(store, lead.id, await blackboard(), report="done")

    assert [p.subjects for p in finished.proposals] == [first.new_entities]


async def test_entities_a_lead_only_merged_into_propose_nothing(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    earlier = await run_adapter_output(store, tmp_path, "dns", seeds, domain("www.example.com"))
    lead = await running_lead(store, seeds)
    await run_in_lead(store, tmp_path, lead, "subfinder", domain("www.example.com"))

    finished = await finish_lead(store, lead.id, await blackboard(), report="done")

    assert earlier.new_entities
    assert finished.proposals == ()


async def test_the_depth_cap_stops_proposals_beyond_max_depth(store: Store, tmp_path: Path) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    at_cap = await running_lead(store, seeds, depth=1)
    await run_in_lead(store, tmp_path, at_cap, "subfinder", domain("a.example.com"))
    beyond = await running_lead(store, seeds, depth=2)
    await run_in_lead(store, tmp_path, beyond, "subfinder", domain("b.example.com"))
    board = await blackboard(max_depth=2)

    allowed = await finish_lead(store, at_cap.id, board, report="done")
    stopped = await finish_lead(store, beyond.id, board, report="done")

    assert [p.depth for p in allowed.proposals] == [2]
    assert stopped.proposals == ()


async def test_under_passive_a_finished_leads_proposals_are_auto_approved_and_audited(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    await run_in_lead(store, tmp_path, lead, "subfinder", domain("www.example.com"))
    board = await blackboard(policy=AutoApprovePolicy.PASSIVE)

    finished = await finish_lead(store, lead.id, board, report="done")

    (proposal,) = finished.proposals
    assert proposal.state is LeadState.APPROVED
    log = await store.audit_log(INVESTIGATION)
    assert [(e.actor, e.action, e.subject) for e in log[-3:]] == [
        (Actor.SYSTEM, "lead_done", lead.id),
        (Actor.BLACKBOARD, "lead_proposed", proposal.id),
        (Actor.AUTO_APPROVE, "lead_approved", proposal.id),
    ]


class BrokenBlackboard(Blackboard):
    """A blackboard that fails while proposing, after the lead's transition is written."""

    @override
    async def propose_for_lead(self, tx: Transaction, lead: VanteId) -> list[Lead]:
        raise RuntimeError("the disk is full")


async def test_finishing_a_lead_is_one_transaction(store: Store, tmp_path: Path) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    await run_in_lead(store, tmp_path, lead, "subfinder", domain("www.example.com"))
    log_before = await store.audit_log(INVESTIGATION)
    board = BrokenBlackboard(specialists=(), policy=AutoApprovePolicy.OFF, max_depth=2)

    with pytest.raises(RuntimeError, match="the disk is full"):
        await finish_lead(store, lead.id, board, report="done")

    assert (await store.get_lead(lead.id)).state is LeadState.RUNNING
    assert await store.audit_log(INVESTIGATION) == log_before
    assert [lead.id for lead in await store.list_leads(INVESTIGATION)] == [lead.id]


async def test_finishing_a_lead_needs_exactly_one_of_a_report_and_an_error(
    store: Store,
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    lead = await running_lead(store, seeds)
    board = await blackboard()

    with pytest.raises(ValueError, match="report or an error"):
        await finish_lead(store, lead.id, board)
    with pytest.raises(ValueError, match="report or an error"):
        await finish_lead(store, lead.id, board, report="done", error="failed")


@pytest.mark.parametrize(
    "containers",
    [
        FakeContainerCli(
            results={"info": Completed(exit_status=1, stdout="", stderr=f"{DAEMON_DOWN}\n")},
            missing_images={SUBFINDER},
        ),
        FakeContainerCli(not_installed=True, missing_images={SUBFINDER}),
    ],
    ids=["daemon-not-running", "cli-missing"],
)
async def test_container_only_specialist_proposes_nothing_without_runtime(
    store: Store, tmp_path: Path, containers: FakeContainerCli
) -> None:
    registry = fixture_registry()
    catalog = {
        **bundled_specialists(registry),
        "sub-only": specialist("sub-only", "subfinder"),
    }
    board = await blackboard(catalog=catalog, registry=registry, containers=containers)

    seeds = await add_seeds(store, domain("example.com"))
    async with store.write() as tx:
        from_seeds = await board.propose_for_seeds(tx, INVESTIGATION, seeds)
    assert [lead.specialist for lead in from_seeds] == ["infra-mapper"]

    lead = await running_lead(store, seeds)
    await run_in_lead(store, tmp_path, lead, "dns", domain("www.example.com"))
    finished = await finish_lead(store, lead.id, board, report="done")
    assert [proposal.specialist for proposal in finished.proposals] == ["infra-mapper"]


@pytest.mark.parametrize(
    ("policy", "scope", "allow_active", "approved"),
    [
        (AutoApprovePolicy.OFF, Scope.PASSIVE, False, False),
        (AutoApprovePolicy.OFF, Scope.ACTIVE, True, False),
        (AutoApprovePolicy.PASSIVE, Scope.PASSIVE, False, True),
        (AutoApprovePolicy.PASSIVE, Scope.ACTIVE, True, False),
        (AutoApprovePolicy.ON, Scope.PASSIVE, False, True),
        (AutoApprovePolicy.ON, Scope.ACTIVE, False, False),
        (AutoApprovePolicy.ON, Scope.ACTIVE, True, True),
    ],
)
async def test_the_policy_approves_only_within_the_investigation_scope(
    store: Store, policy: AutoApprovePolicy, scope: Scope, allow_active: bool, approved: bool
) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            specialist="infra-mapper",
            subjects=[subject],
            rationale="map it",
            scope=scope,
            proposed_by=Actor.BLACKBOARD,
            depth=0,
            policy=policy,
            allow_active=allow_active,
        )

    assert (lead.state is LeadState.APPROVED) is approved


def test_only_active_leads_outside_a_passive_investigation_are_refused() -> None:
    assert scope_refusal(Scope.PASSIVE, allow_active=False) is None
    assert scope_refusal(Scope.ACTIVE, allow_active=True) is None
    reason = scope_refusal(Scope.ACTIVE, allow_active=False)
    assert reason is not None
    assert "allow_active = true" in reason


async def test_a_passive_investigation_leaves_off_active_pairs_and_approves_dns(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        policy=AutoApprovePolicy.ON,
        catalog={"mapper": specialist("mapper", "dns", "subfinder")},
        registry=active_subfinder_registry(tmp_path),
    )

    async with store.write() as tx:
        (lead,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert lead.scope is Scope.PASSIVE
    assert lead.state is LeadState.APPROVED
    assert "subfinder on e1" in lead.rationale


async def test_under_on_an_investigation_allowing_active_approves_an_active_lead(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        policy=AutoApprovePolicy.ON,
        allow_active=True,
        catalog={"mapper": specialist("mapper", "dns", "subfinder")},
        registry=active_subfinder_registry(tmp_path),
    )

    async with store.write() as tx:
        (lead,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert lead.scope is Scope.ACTIVE
    assert lead.state is LeadState.APPROVED
    log = await store.audit_log(INVESTIGATION)
    assert log[-1].details["policy"] == "on"


async def test_proposal_names_the_url_left_without_a_permitted_adapter(
    store: Store, tmp_path: Path
) -> None:
    registry, reader = per_host_reader(tmp_path)
    board = await blackboard(catalog={"reader": reader}, registry=registry)
    seeds = await add_seeds(
        store,
        domain("example.com"),
        Entity(type=EntityType.URL, value="https://www.example.com/"),
        Entity(type=EntityType.URL, value="https://news.org/"),
    )
    async with store.write() as tx:
        (lead,) = await board.propose_for_seeds(tx, INVESTIGATION, seeds)
    assert lead.subjects == (seeds[2].id,)
    assert "example.com is a subject host" in lead.rationale
    assert "e2 stays out of the lead" in lead.rationale


async def test_an_unavailable_passive_adapter_cannot_keep_a_subject_in_a_passive_proposal(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        DnsAdapter, "manifest", replace(DnsAdapter.manifest, scope=AdapterScope.ACTIVE)
    )
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        catalog={"mapper": specialist("mapper", "dns", "subfinder")},
        containers=FakeContainerCli(not_installed=True),
    )
    async with store.write() as tx:
        assert await board.propose_for_seeds(tx, INVESTIGATION, seeds) == []
