"""What the blackboard proposes when a lead finishes (ADR-0022, ADR-0023)."""

from pathlib import Path
from typing import override

import pytest
from blackboard_support import (
    INVESTIGATION,
    add_seeds,
    blackboard,
    domain,
    run_adapter_output,
    run_in_lead,
    running_lead,
    specialist,
)
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_registry import SUBFINDER_IMAGE as SUBFINDER
from fake_registry import fixture_registry

from vante.blackboard import (
    Blackboard,
    finish_lead,
)
from vante.config import AutoApprovePolicy, BlackboardSettings, Config
from vante.container_runner import Completed
from vante.schema import (
    Entity,
    EntityType,
    VanteId,
)
from vante.specialists import bundled_specialists
from vante.store import (
    Actor,
    Lead,
    LeadState,
    LeadTransition,
    Store,
    Transaction,
)

pytestmark = pytest.mark.usefixtures("registry_specialists")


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
        await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
        await tx.transition_lead(lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))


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
        await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.SYSTEM))
        await tx.transition_lead(lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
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
    board = await blackboard(Config(blackboard=BlackboardSettings(max_depth=2)))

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
    board = await blackboard(Config(auto_approve=AutoApprovePolicy.PASSIVE))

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
