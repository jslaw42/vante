"""How many jobs and containers the lead dispatcher runs at once, and in what order."""

import asyncio
from pathlib import Path
from typing import Any, override

import pytest
from dispatcher_support import create_approved_lead
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    fixture_registry,
)
from langchain_core.messages import BaseMessage

from vante.agents import OpenProject, Surroundings
from vante.agents.checkpoints import open_checkpointer
from vante.agents.dispatcher import LeadDispatcher
from vante.schema import (
    Entity,
    EntityType,
)
from vante.store import AnalystInput, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_dispatcher_describes_a_job_waiting_for_a_free_slot(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (acme_project / "vante.toml").write_text("[concurrency]\nspecialists = 1\n", encoding="utf-8")
    release = asyncio.Event()

    class BlockingModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await release.wait()
            return await super()._agenerate(*args, **kwargs)

    install_model(
        monkeypatch,
        lambda *_: BlockingModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        first = await create_approved_lead(store)
        second = await create_approved_lead(store, rationale="look again")
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        dispatcher.start(first.id)
        dispatcher.start(second.id)
        async with asyncio.timeout(5):
            while not (job := dispatcher.progress.job(second.id)) or not job.specialist:
                await asyncio.sleep(0.01)
            assert job.started_at is None
            assert job.subjects == ("example.com",)
            assert job.rationale == "look again"
            release.set()
            await dispatcher.drain()


async def test_dispatcher_starts_jobs_in_order_however_long_describing_them_takes(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (acme_project / "vante.toml").write_text("[concurrency]\nspecialists = 1\n", encoding="utf-8")
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        async with store.write() as tx:
            evidence = await tx.record_evidence(AnalystInput("acme", "hosts"))
            hosts = [
                await tx.upsert_entity(
                    Entity(type=EntityType.DOMAIN, value=f"h{n}.example.com"), evidence=evidence
                )
                for n in range(30)
            ]
        first = await create_approved_lead(store, subjects=[host.id for host in hosts])
        second = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        dispatcher.start(first.id)
        dispatcher.start(second.id)
        finished = await asyncio.wait_for(dispatcher.drain(), 5)

    started = [result.lead.started_at for result in finished]
    assert started[0] is not None
    assert started[1] is not None
    assert started[0] < started[1]


async def test_dispatcher_caps_concurrent_specialists_at_concurrency_specialists(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (acme_project / "vante.toml").write_text("[concurrency]\nspecialists = 2\n", encoding="utf-8")

    active = 0
    peak = 0
    two_active = asyncio.Event()
    release = asyncio.Event()

    class BlockingScriptedModel(ScriptedChatModel):
        @override
        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_active.set()
            try:
                await release.wait()
                return self._next_result(messages, kwargs)
            finally:
                active -= 1

    install_model(
        monkeypatch,
        lambda *_: BlockingScriptedModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        leads = [await create_approved_lead(store, rationale=f"lead {i}") for i in range(5)]
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        tasks = await dispatcher.dispatch_approved("acme")
        assert len(tasks) == 5

        await asyncio.wait_for(two_active.wait(), timeout=2.0)
        await asyncio.sleep(0.03)
        assert active == 2
        assert peak == 2
        running_in_store = await store.list_leads("acme", state=LeadState.RUNNING)
        assert len(running_in_store) == 2

        release.set()
        results = await dispatcher.drain()

        assert len(results) == 5
        assert all(r.lead.state is LeadState.DONE for r in results)
        assert peak == 2
        assert {r.lead.id for r in results} == {lead.id for lead in leads}


async def test_dispatcher_caps_concurrent_containers_across_concurrent_specialists(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (acme_project / "vante.toml").write_text(
        "[concurrency]\nspecialists = 4\ncontainers = 2\n", encoding="utf-8"
    )

    active_containers = 0
    peak_containers = 0
    two_containers = asyncio.Event()
    release_containers = asyncio.Event()

    class TrackingCli(FakeContainerCli):
        @override
        async def run(self, args: Any, *, stdin: bytes, env: Any = None) -> Any:
            nonlocal active_containers, peak_containers
            active_containers += 1
            peak_containers = max(peak_containers, active_containers)
            if active_containers == 2:
                two_containers.set()
            try:
                await release_containers.wait()
                return await super().run(args, stdin=stdin, env=env)
            finally:
                active_containers -= 1

    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    )
                ),
                ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),)),
            ]
        ),
    )
    containers = TrackingCli(stdout=FOUND_WWW)

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        async with store.write() as tx:
            ev = await tx.record_evidence(AnalystInput(investigation="acme", description="extra"))
            await tx.upsert_entity(Entity(type=EntityType.DOMAIN, value="a.test"), evidence=ev)
        for i in range(4):
            await create_approved_lead(store, rationale=f"container lead {i}")

        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
        )
        await dispatcher.dispatch_approved("acme")

        await asyncio.wait_for(two_containers.wait(), timeout=2.0)
        await asyncio.sleep(0.03)
        # All 4 specialists are running, while at most 2 containers are active!
        assert len(await store.list_leads("acme", state=LeadState.RUNNING)) == 4
        assert active_containers == 2
        assert peak_containers == 2

        release_containers.set()
        results = await dispatcher.drain()

        assert len(results) == 4
        assert all(r.lead.state is LeadState.DONE for r in results)
        assert peak_containers == 2
        assert len(containers.runs) == 4


async def test_a_lead_restarted_before_the_old_task_is_reaped_stays_tracked(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    class BlockingScriptedModel(ScriptedChatModel):
        @override
        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Any:
            await release.wait()
            return self._next_result(messages, kwargs)

    install_model(
        monkeypatch,
        lambda *_: BlockingScriptedModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        old = dispatcher.start(lead.id)
        await asyncio.sleep(0.03)
        old.cancel()
        while not old.done():
            await asyncio.sleep(0)
        # The old task is done, but its done-callback hasn't run yet.
        new = dispatcher.start(lead.id)
        assert new is not old
        await asyncio.sleep(0)

        assert dispatcher.active_leads() == (lead.id,)
        release.set()
        await new
