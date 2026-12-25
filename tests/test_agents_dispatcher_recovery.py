"""Jobs that end early: what happens to the lead, its containers and its checkpoint thread."""

import asyncio
import sqlite3
import threading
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
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from vante.agents import DispatchCallbacks, OpenProject, Surroundings, _lead_run
from vante.agents.checkpoints import open_checkpointer
from vante.agents.dispatcher import LeadDispatcher
from vante.agents.specialist import thread_id
from vante.schema import (
    VanteId,
)
from vante.store import Actor, Lead, LeadState, LeadTransition, Store
from vante.store import store as store_module

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_dispatcher_cancellation_kills_container_and_returns_lead_to_approved_with_audit(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    containers = FakeContainerCli(stdout=FOUND_WWW, hangs=True)

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
        )
        task = dispatcher.start(lead.id)
        while not containers.runs and not task.done():
            await asyncio.sleep(0.01)
        assert not task.done()
        assert (await store.get_lead(lead.id)).state is LeadState.RUNNING

        cancelled = await dispatcher.cancel(lead.id)

        assert cancelled is True
        assert len(containers.kills) == 1
        updated = await store.get_lead(lead.id)
        assert updated.state is LeadState.APPROVED
        assert updated.started_at is None

        audit = await store.audit_log("acme")
        cancel_entries = [
            e
            for e in audit
            if e.subject == lead.id
            and e.action == "lead_approved"
            and e.details.get("from") == "running"
        ]
        assert len(cancel_entries) == 1
        assert cancel_entries[0].actor is Actor.SYSTEM
        assert cancel_entries[0].details.get("reason") == "cancelled"


async def test_interrupted_lead_resumes_thread_while_retried_failed_lead_starts_fresh(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = fixture_registry()

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        # --- Part A: Interrupted lead resumes its thread with no dangling tool calls ---
        lead_a = await create_approved_lead(store, rationale="interrupt me")
        model_a1 = ScriptedChatModel(
            script=[
                ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                    )
                ),
            ]
        )
        install_model(monkeypatch, lambda *_: model_a1)
        hanging = FakeContainerCli(stdout=FOUND_WWW, hangs=True)
        dispatcher_a1 = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(registry=reg, containers=hanging, transport=dns_transport()),
        )
        task = dispatcher_a1.start(lead_a.id)
        while not hanging.runs and not task.done():
            await asyncio.sleep(0.01)
        await dispatcher_a1.cancel(lead_a.id)
        assert (await store.get_lead(lead_a.id)).state is LeadState.APPROVED

        model_a2 = ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Resumed OK."}),))]
        )
        install_model(monkeypatch, lambda *_: model_a2)
        dispatcher_a2 = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=reg,
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        finished_a = await dispatcher_a2.run_lead(lead_a.id)
        assert finished_a.lead.state is LeadState.DONE
        resumed_msgs = model_a2.calls[0].messages
        assert any(isinstance(m, ToolMessage) and m.name == "find_entities" for m in resumed_msgs)
        answered = {m.tool_call_id for m in resumed_msgs if isinstance(m, ToolMessage)}
        for msg in resumed_msgs:
            if isinstance(msg, AIMessage):
                for tc in msg.tool_calls:
                    assert tc["id"] in answered

        # --- Part B: Retried failed lead deletes its thread and starts fresh ---
        lead_b = await create_approved_lead(store, rationale="fail then retry")
        model_b1 = ScriptedChatModel(
            script=[
                ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {}),)),
                ScriptedTurn(content="failed on attempt 1"),
            ]
        )
        install_model(monkeypatch, lambda *_: model_b1)
        dispatcher_b = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=reg,
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        failed_b = await dispatcher_b.run_lead(lead_b.id)
        assert failed_b.lead.state is LeadState.FAILED
        assert (
            await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id(lead_b.id)}})
            is not None
        )

        # Re-approve failed lead -> must delete old thread and start fresh!
        async with store.write() as tx:
            await tx.transition_lead(lead_b.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))

        model_b2 = ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Fresh retry."}),))]
        )
        install_model(monkeypatch, lambda *_: model_b2)
        retried_b = await dispatcher_b.run_lead(lead_b.id)

        assert retried_b.lead.state is LeadState.DONE
        assert retried_b.lead.result_summary == "Fresh retry."
        # No messages from attempt 1 (no find_entities ToolMessage, no attempt 1 AIMessage)!
        retry_msgs = model_b2.calls[0].messages
        assert not any(isinstance(m, (AIMessage, ToolMessage)) for m in retry_msgs)


async def test_cancelling_a_lead_while_it_finishes_returns_it_to_approved(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    finishing = asyncio.Event()

    async def finish_lead_waiting_for_the_write_lock(*_args: Any, **_kwargs: Any) -> Any:
        finishing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_lead_run, "finish_lead", finish_lead_waiting_for_the_write_lock)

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
        dispatcher.start(lead.id)
        await asyncio.wait_for(finishing.wait(), timeout=2.0)

        assert await dispatcher.cancel(lead.id) is True

        assert (await store.get_lead(lead.id)).state is LeadState.APPROVED


@pytest.mark.parametrize(
    ("committing", "expected"),
    [(LeadState.RUNNING, LeadState.APPROVED), (LeadState.DONE, LeadState.DONE)],
)
async def test_cancellation_respects_the_in_flight_commit(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch, committing: LeadState, expected: LeadState
) -> None:
    # Only the writer thread can pause exactly between the state update and its commit.
    # This reproduces the race in #161 without relying on scheduling or sleeps.
    finish = ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=[finish]))
    loop = asyncio.get_running_loop()
    commit_started = asyncio.Event()
    land_commit = threading.Event()
    real_commit = store_module._commit

    def hold_commit(conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT 1 FROM leads WHERE state = ?", (committing.value,)).fetchone():
            loop.call_soon_threadsafe(commit_started.set)
            land_commit.wait(timeout=5.0)
        real_commit(conn)

    monkeypatch.setattr(store_module, "_commit", hold_commit)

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
        dispatcher.start(lead.id)
        await asyncio.wait_for(commit_started.wait(), timeout=2.0)

        # The commit lands once the reset has looked: after a read on the reader connection,
        # or as soon as a write is queued behind it on the writer.
        real_get_lead, real_write = store.get_lead, store.write

        async def get_lead_then_land(lead_id: VanteId) -> Lead:
            try:
                return await real_get_lead(lead_id)
            finally:
                land_commit.set()

        def land_then_write() -> Any:
            land_commit.set()
            return real_write()

        monkeypatch.setattr(store, "get_lead", get_lead_then_land)
        monkeypatch.setattr(store, "write", land_then_write)

        assert await dispatcher.cancel(lead.id) is True

        async with store.write():
            pass  # Anything still queued on the writer has landed.
        assert (await real_get_lead(lead.id)).state is expected
        resets = [
            e
            for e in await store.audit_log("acme")
            if e.subject == lead.id and e.details.get("reason") == "cancelled"
        ]
        if expected is LeadState.APPROVED:
            assert [entry.actor for entry in resets] == [Actor.SYSTEM]
        else:
            assert resets == []


async def test_a_failing_finish_returns_the_lead_to_approved_and_propagates(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )

    async def failing_finish_lead(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("disk full")

    monkeypatch.setattr(_lead_run, "finish_lead", failing_finish_lead)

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

        with pytest.raises(RuntimeError, match="disk full"):
            await dispatcher.run_lead(lead.id)

        assert (await store.get_lead(lead.id)).state is LeadState.APPROVED


async def test_cancelling_while_the_usage_row_waits_for_the_write_lock_still_records_it(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_answered = asyncio.Event()
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):

        async def hold_write_lock() -> None:
            async with store.write():
                lock_held.set()
                await release_lock.wait()

        class LockHoldingModel(ScriptedChatModel):
            @override
            async def _agenerate(
                self,
                messages: list[BaseMessage],
                stop: list[str] | None = None,
                run_manager: Any = None,
                **kwargs: Any,
            ) -> Any:
                holder = asyncio.get_running_loop().create_task(hold_write_lock())
                holders.append(holder)
                await lock_held.wait()
                model_answered.set()
                return self._next_result(messages, kwargs)

        holders: list[asyncio.Task[None]] = []
        install_model(
            monkeypatch,
            lambda *_: LockHoldingModel(
                script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
            ),
        )
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(stdout=FOUND_WWW),
                transport=dns_transport(),
            ),
        )
        task = dispatcher.start(lead.id)
        await asyncio.wait_for(model_answered.wait(), timeout=2.0)
        await asyncio.sleep(0.03)

        task.cancel()
        await asyncio.sleep(0.01)
        release_lock.set()
        await asyncio.gather(*holders)
        with pytest.raises(asyncio.CancelledError):
            await task

        usage = await store.list_usage("acme")
        assert [row.lead for row in usage] == [lead.id]
        assert (await store.get_lead(lead.id)).state is LeadState.APPROVED


async def test_cancel_returns_false_instead_of_reraising_task_exception(
    acme_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    errors: list[tuple[VanteId, BaseException]] = []

    async with (
        await Store.open(acme_project) as store,
        open_checkpointer(acme_project) as checkpointer,
    ):
        lead = await create_approved_lead(store)
        dispatcher = LeadDispatcher(
            OpenProject(project=acme_project, store=store, checkpointer=checkpointer),
            Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
            callbacks=DispatchCallbacks(on_error=lambda lid, exc: errors.append((lid, exc))),
        )

        async def _failing_run(_lead_id: VanteId) -> Any:
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise RuntimeError("cleanup exploded") from None

        monkeypatch.setattr(dispatcher, "_run_one", _failing_run)
        dispatcher.start(lead.id)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        assert await dispatcher.cancel(lead.id) is False
        await asyncio.sleep(0)

    assert len(errors) == 1
    assert errors[0][0] == lead.id
    assert "cleanup exploded" in str(errors[0][1])
