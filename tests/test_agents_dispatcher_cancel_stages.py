"""Cancelling a lead's job at each stage before it runs: what stays approved, held or asked."""

import asyncio
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import E1, SUBFINDER_IMAGE, active_subfinder_registry, fixture_registry

from vante.agents import LeadDispatcher, LeadHeldError, open_checkpointer
from vante.schema import Scope, VanteId
from vante.store import Actor, Lead, LeadState, Store
from vante.store import store as store_module

pytestmark = pytest.mark.usefixtures("session_environment")

type Cancel = Callable[[LeadDispatcher, VanteId], Awaitable[bool]]


async def approved_lead(store: Store, *, scope: Scope = Scope.PASSIVE) -> Lead:
    async with store.write() as tx:
        lead = await tx.create_lead(
            "acme",
            specialist="infra-mapper",
            subjects=[E1],
            rationale="map seed",
            scope=scope,
            proposed_by=Actor.ANALYST,
        )
        return await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)


async def actions(store: Store, lead: VanteId) -> list[tuple[str, Actor]]:
    return [(e.action, e.actor) for e in await store.audit_log("acme") if e.subject == lead]


def install_finishing_model(monkeypatch: pytest.MonkeyPatch) -> None:
    finish = ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=[finish]))


class StallingPull(FakeContainerCli):
    """A container CLI whose first pull never ends."""

    def __init__(self) -> None:
        super().__init__(missing_images={SUBFINDER_IMAGE})
        self.stalled = asyncio.Event()

    @override
    async def pull(self, reference: str, **options: Any) -> None:
        if not self.stalled.is_set():
            self.stalled.set()
            await asyncio.Event().wait()
        await super().pull(reference, **options)


@pytest.mark.parametrize("stage", ["question", "pull"])
@pytest.mark.parametrize(
    ("cancel", "entries"),
    [
        (LeadDispatcher.cancel, []),
        (LeadDispatcher.cancel_as_analyst, [("lead_cancelled", Actor.ANALYST)]),
    ],
    ids=["system", "analyst"],
)
async def test_cancelling_before_the_image_is_pulled_leaves_the_lead_approved(
    acme_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    cancel: Cancel,
    entries: list[tuple[str, Actor]],
) -> None:
    install_finishing_model(monkeypatch)
    containers = StallingPull()
    asked = asyncio.Event()

    async def confirm(_name: str) -> bool:
        if stage == "question" and not asked.is_set():
            asked.set()
            containers.stalled.set()
            await asyncio.Event().wait()
        return True

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
        asyncio.timeout(5),
    ):
        first, second = await approved_lead(store), await approved_lead(store)
        before = await actions(store, first.id)
        dispatcher = LeadDispatcher(
            project=acme_project,
            store=store,
            checkpointer=checkpointer,
            registry=fixture_registry(),
            containers=containers,
            confirm_pull=confirm,
        )
        dispatcher.start(first.id)
        await containers.stalled.wait()
        waiting = dispatcher.start(second.id)

        assert await cancel(dispatcher, first.id) is True

        assert await store.get_lead(first.id) == first
        assert await actions(store, first.id) == [*before, *entries]
        # The next lead gets its turn to ask, and nothing counts as declined.
        assert (await waiting).lead.state is LeadState.DONE
        assert containers.pulls == [SUBFINDER_IMAGE]


async def test_cancelling_while_the_lead_is_being_held_keeps_the_hold(
    acme_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    holding = asyncio.Event()
    land_commit = threading.Event()
    real_commit = store_module._commit

    def stop_at_the_hold(conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT 1 FROM audit_log WHERE action = 'lead_held'").fetchone():
            loop.call_soon_threadsafe(holding.set)
            land_commit.wait(timeout=5.0)
        real_commit(conn)

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
        asyncio.timeout(5),
    ):
        # Approved as active in an investigation that no longer permits it.
        lead = await approved_lead(store, scope=Scope.ACTIVE)
        monkeypatch.setattr(store_module, "_commit", stop_at_the_hold)
        dispatcher = LeadDispatcher(
            project=acme_project,
            store=store,
            checkpointer=checkpointer,
            registry=active_subfinder_registry(tmp_path),
            containers=FakeContainerCli(),
        )
        dispatcher.start(lead.id)
        await holding.wait()
        cancelling = asyncio.create_task(dispatcher.cancel_as_analyst(lead.id))
        await asyncio.sleep(0)
        land_commit.set()

        # The hold landed, so there was no approved lead left to cancel.
        assert await cancelling is False
        assert (await store.get_lead(lead.id)).state is LeadState.PROPOSED
        assert (await actions(store, lead.id))[-1] == ("lead_held", Actor.SYSTEM)


async def test_cancelling_a_held_lead_does_nothing(acme_project: Path, tmp_path: Path) -> None:
    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await approved_lead(store, scope=Scope.ACTIVE)
        dispatcher = LeadDispatcher(
            project=acme_project,
            store=store,
            checkpointer=checkpointer,
            registry=active_subfinder_registry(tmp_path),
            containers=FakeContainerCli(),
        )
        with pytest.raises(LeadHeldError):
            await dispatcher.run_lead(lead.id)
        before = await store.audit_log()

        assert await dispatcher.cancel_as_analyst(lead.id) is False

        assert await store.audit_log() == before
