"""The analyst cancelling a lead's job, without a session (ADR-0041)."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from dispatcher_support import audited_actions
from fake_containers import FakeContainerCli
from fake_registry import fixture_registry
from session_support import setup_project

from vante.agents import (
    DispatchCallbacks,
    LeadDispatcher,
    OpenProject,
    Surroundings,
    _lead_run,
    open_checkpointer,
)
from vante.agents._lead_run import LeadJobs
from vante.agents.specialist import SpecialistOutcome
from vante.schema import VanteId
from vante.store import Actor, LeadState, Store, Transaction

pytestmark = pytest.mark.usefixtures("session_environment")

L1, L2 = VanteId.parse("l1"), VanteId.parse("l2")


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    """A project with one job at a time and two approved leads, l1 and l2."""
    project = await setup_project(tmp_path)
    with (project / "vante.toml").open("a", encoding="utf-8") as config:
        config.write("\n[concurrency]\nspecialists = 1\n")
    async with await Store.open(project) as store, store.write() as tx:
        first = await tx.get_lead(L1)
        await tx.create_lead(
            "acme",
            specialist=first.specialist,
            subjects=first.subjects,
            rationale="again",
            proposed_by=Actor.ANALYST,
        )
        for lead in (L1, L2):
            await tx.transition_lead(lead, LeadState.APPROVED, actor=Actor.ANALYST)
    return project


@asynccontextmanager
async def running_l1(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    outcome: Callable[[], SpecialistOutcome] | None = None,
    callbacks: DispatchCallbacks | None = None,
) -> AsyncGenerator[tuple[Store, LeadDispatcher]]:
    """A dispatcher whose l1 is running, until cancelled unless `outcome` ends it."""
    started = asyncio.Event()

    async def run_specialist(*_args: Any, **_kwargs: Any) -> SpecialistOutcome:
        started.set()
        if outcome is None:
            await asyncio.Event().wait()
            raise AssertionError("never set")
        return outcome()

    monkeypatch.setattr(LeadJobs, "_run_specialist", run_specialist)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        dispatcher = LeadDispatcher(
            OpenProject(project=project, store=store, checkpointer=checkpointer),
            Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            callbacks=callbacks,
        )
        dispatcher.start(L1)
        async with asyncio.timeout(5):
            await started.wait()
            yield store, dispatcher
            await dispatcher.cancel_all()


async def test_cancelling_a_running_lead_writes_both_entries_in_one_transaction(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_l1(project, monkeypatch) as (store, dispatcher):
        writes = 0
        real_write = store.write

        def counted() -> Any:
            nonlocal writes
            writes += 1
            return real_write()

        monkeypatch.setattr(store, "write", counted)
        assert await dispatcher.cancel_as_analyst(L1) is True

        assert writes == 1
        assert (await store.get_lead(L1)).state is LeadState.APPROVED
        assert (await audited_actions(store, L1))[-2:] == [
            ("lead_approved", Actor.SYSTEM),
            ("lead_cancelled", Actor.ANALYST),
        ]


async def test_a_running_lead_isnt_returned_without_the_analysts_entry(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_audit(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("disk full")

    async with running_l1(project, monkeypatch) as (store, dispatcher):
        before = await audited_actions(store, L1)
        monkeypatch.setattr(Transaction, "append_audit", failing_audit)

        assert await dispatcher.cancel_as_analyst(L1) is False

        # Opening the project again recovers it, like any interrupted lead.
        assert (await store.get_lead(L1)).state is LeadState.RUNNING
        assert await audited_actions(store, L1) == before


async def test_cancelling_a_queued_lead_writes_only_the_analysts_entry(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_l1(project, monkeypatch) as (store, dispatcher):
        dispatcher.start(L2)
        await asyncio.sleep(0)
        before = await store.get_lead(L2)
        entries = await audited_actions(store, L2)

        assert await dispatcher.cancel_as_analyst(L2) is True

        assert await store.get_lead(L2) == before
        assert await audited_actions(store, L2) == [*entries, ("lead_cancelled", Actor.ANALYST)]
        assert dispatcher.active_leads() == (L1,)


async def test_cancelling_while_the_lead_finishes_writes_the_analysts_entry(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finishing = asyncio.Event()

    async def finish_waiting_for_the_write_lock(*_args: Any, **_kwargs: Any) -> Any:
        finishing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_lead_run, "finish_lead", finish_waiting_for_the_write_lock)
    async with running_l1(
        project, monkeypatch, outcome=lambda: SpecialistOutcome(report="Done.")
    ) as (store, dispatcher):
        await finishing.wait()

        assert await dispatcher.cancel_as_analyst(L1) is True

        assert (await store.get_lead(L1)).state is LeadState.APPROVED
        assert (await audited_actions(store, L1))[-2:] == [
            ("lead_approved", Actor.SYSTEM),
            ("lead_cancelled", Actor.ANALYST),
        ]


async def test_a_lead_that_finished_first_isnt_recorded_as_cancelled(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finishing = asyncio.Event()

    async def on_finish(_finished: Any) -> None:
        finishing.set()
        await asyncio.Event().wait()

    async with running_l1(
        project,
        monkeypatch,
        outcome=lambda: SpecialistOutcome(report="Done."),
        callbacks=DispatchCallbacks(on_finish=on_finish),
    ) as (store, dispatcher):
        await finishing.wait()

        assert await dispatcher.cancel_as_analyst(L1) is False

        assert (await store.get_lead(L1)).state is LeadState.DONE
        assert ("lead_cancelled", Actor.ANALYST) not in await audited_actions(store, L1)


async def test_cancelling_a_lead_without_a_job_writes_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_l1(project, monkeypatch) as (store, dispatcher):
        before = await store.audit_log()

        assert await dispatcher.cancel_as_analyst(L2) is False
        assert await dispatcher.cancel_as_analyst(VanteId.parse("l99")) is False

        assert await store.audit_log() == before


async def test_a_shutdown_isnt_recorded_as_the_analysts_decision(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_l1(project, monkeypatch) as (store, dispatcher):
        await dispatcher.cancel_all()

        assert (await audited_actions(store, L1))[-1] == ("lead_approved", Actor.SYSTEM)
