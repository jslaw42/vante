"""Images the lead dispatcher asks about and pulls before a lead starts (ADR-0020)."""

import asyncio
from pathlib import Path

import httpx2
import pytest
from dispatcher_support import create_approved_lead
from fake_containers import FakeContainerCli
from fake_dns import dns_transport, replay_fixtures
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    SUBFINDER_IMAGE,
    active_subfinder_registry,
    fixture_registry,
)

from vante.agents import DispatchCallbacks, OpenProject, Surroundings
from vante.agents.checkpoints import open_checkpointer
from vante.agents.dispatcher import LeadDispatcher
from vante.config import AutoApprovePolicy
from vante.schema import (
    EntityType,
)
from vante.specialists import Specialist
from vante.store import LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_dispatcher_fails_lead_with_pull_hint_when_no_adapters_are_startable(
    acme_project: Path,
) -> None:
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    subfinder_only = Specialist(
        name="subfinder-only",
        description="Only subfinder",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("subfinder",),
        prompt="Run subfinder.",
    )

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store, specialist="subfinder-only")
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=reg,
                specialists={"subfinder-only": subfinder_only},
                containers=containers,
                transport=dns_transport(),
            ),
        )
        finished = await dispatcher.run_lead(lead.id)

        assert finished.lead.state is LeadState.FAILED
        assert finished.lead.error is not None
        assert "vante tools pull subfinder" in finished.lead.error


async def test_concurrent_leads_share_one_decline_and_fail_with_pull_hint(
    acme_project: Path,
) -> None:
    containers = FakeContainerCli(missing_images={SUBFINDER_IMAGE})
    specialist = Specialist(
        name="subfinder-only",
        description="Only subfinder",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("subfinder",),
        prompt="Run subfinder.",
    )
    questions: list[str] = []

    async def decline(name: str) -> bool:
        questions.append(name)
        await asyncio.sleep(0)
        return False

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        leads = [await create_approved_lead(store, specialist=specialist.name) for _ in range(2)]
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                specialists={specialist.name: specialist},
                containers=containers,
            ),
            callbacks=DispatchCallbacks(confirm_pull=decline),
        )
        results = await asyncio.gather(*(dispatcher.run_lead(lead.id) for lead in leads))
        assert questions == ["subfinder"]
        assert not containers.pulls
        for result in results:
            assert result.lead.state is LeadState.FAILED
            assert "vante tools pull subfinder" in (result.lead.error or "")


async def test_failed_pull_finishes_lead_with_retry_hint(acme_project: Path) -> None:
    containers = FakeContainerCli(
        missing_images={SUBFINDER_IMAGE}, pull_errors={SUBFINDER_IMAGE: "registry offline"}
    )

    async def accept(name: str) -> bool:
        return True

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(registry=fixture_registry(), containers=containers),
            callbacks=DispatchCallbacks(confirm_pull=accept),
        )
        result = await dispatcher.run_lead(lead.id)
        assert result.lead.state is LeadState.FAILED
        assert "registry offline" in (result.lead.error or "")
        assert "vante tools pull subfinder" in (result.lead.error or "")


async def test_finishing_lead_cannot_propose_a_specialist_declined_while_it_ran(
    acme_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dns_started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_dns(request: httpx2.Request) -> httpx2.Response:
        dns_started.set()
        await release.wait()
        return replay_fixtures(request)

    async def decline(name: str) -> bool:
        assert name == "subfinder"
        return False

    specialists = {
        name: Specialist(
            name=name,
            description=name,
            accepts=frozenset({EntityType.DOMAIN}),
            adapters=(adapter,),
            prompt="Map domains.",
        )
        for name, adapter in (("dns-only", "dns"), ("subfinder-only", "subfinder"))
    }
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Mapped."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: model)
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        first = await create_approved_lead(store, specialist="dns-only")
        second = await create_approved_lead(store, specialist="subfinder-only")
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                specialists=specialists,
                containers=FakeContainerCli(missing_images={SUBFINDER_IMAGE}),
                transport=httpx2.MockTransport(delayed_dns),
            ),
            callbacks=DispatchCallbacks(
                confirm_pull=decline, auto_approve=lambda: AutoApprovePolicy.PASSIVE
            ),
        )
        running = dispatcher.start(first.id)
        try:
            await asyncio.wait_for(dns_started.wait(), timeout=3)
            declined = await dispatcher.run_lead(second.id)
            assert declined.lead.state is LeadState.FAILED
        finally:
            release.set()
        finished = await running
        assert finished.lead.state is LeadState.DONE
        assert [(p.specialist, p.state) for p in finished.proposals] == [
            ("dns-only", LeadState.APPROVED)
        ]


async def test_a_passive_lead_never_requests_a_pull_for_an_excluded_active_adapter(
    acme_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    asked = []

    async def confirm(name: str) -> bool:
        asked.append(name)
        return False

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=active_subfinder_registry(tmp_path),
                containers=FakeContainerCli(missing_images={SUBFINDER_IMAGE}),
            ),
            callbacks=DispatchCallbacks(confirm_pull=confirm),
        )
        finished = await dispatcher.run_lead(lead.id)
    assert finished.lead.state is LeadState.DONE
    assert asked == []
