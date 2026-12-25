"""The blackboard's lead proposals for new seeds (ADR-0023, ADR-0027)."""

from dataclasses import replace
from pathlib import Path

import pytest
from blackboard_support import (
    INVESTIGATION,
    add_seeds,
    blackboard,
    domain,
    specialist,
)
from fake_containers import FakeContainerCli
from fake_registry import SUBFINDER_IMAGE as SUBFINDER
from fake_registry import active_subfinder_registry
from fake_scope import per_host_reader

from vante.adapters.dns import DnsAdapter
from vante.config import AutoApprovePolicy, Config
from vante.schema import (
    AdapterScope,
    Entity,
    EntityType,
    Scope,
)
from vante.store import (
    Actor,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
)

pytestmark = pytest.mark.usefixtures("registry_specialists")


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


async def test_under_passive_an_active_investigation_keeps_the_active_lead_for_review(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        Config(auto_approve=AutoApprovePolicy.PASSIVE, allow_active=True),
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
    board = await blackboard(Config(specialists=()))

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
    board = await blackboard(Config(auto_approve=AutoApprovePolicy.PASSIVE))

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
        await tx.transition_lead(first.id, LeadTransition(LeadState.DISMISSED, Actor.ANALYST))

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
            "other", NewLead("infra-mapper", [seeds[0].id], "elsewhere", Actor.ANALYST)
        )
    board = await blackboard()

    async with store.write() as tx:
        proposed = await board.propose_for_seeds(tx, INVESTIGATION, seeds)

    assert len(proposed) == 1


async def test_a_passive_investigation_leaves_off_active_pairs_and_approves_dns(
    store: Store, tmp_path: Path
) -> None:
    seeds = await add_seeds(store, domain("example.com"))
    board = await blackboard(
        Config(auto_approve=AutoApprovePolicy.ON),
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
        Config(auto_approve=AutoApprovePolicy.ON, allow_active=True),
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
