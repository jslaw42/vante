"""The order a session opens and closes its parts in, also when one of them fails."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Self, override

import pytest
from fake_containers import FakeContainerCli
from fake_registry import fixture_registry
from fake_terminal import Answer, PanelOutput, Script, capture_console
from session_support import setup_project

from vante.agents import DispatchCallbacks, LeadDispatcher, Surroundings
from vante.approvals import ProviderGate, ProviderNotApproved, ProviderUse
from vante.blackboard import FinishedLead
from vante.config import AutoApprovePolicy
from vante.panel import SessionApp
from vante.project import ProjectLock, project_lock
from vante.redaction import Redactor
from vante.schema import VanteId
from vante.session import Session, SessionHost, _opening, run_session
from vante.store import Actor, LeadState, LeadTransition, Store

pytestmark = pytest.mark.usefixtures("session_environment")

OPENING = [
    "lock",
    "store",
    "checkpointer",
    "config",
    "capabilities",
    "panel",
    "gate",
    "session",
    "dispatcher",
    "on_open",
    "start summary",
    "dispatch",
]
CLOSING = ["cancel jobs", "session summary", "close checkpointer", "close store", "unlock"]


class StageError(Exception):
    pass


class Stages:
    """Records the stages a session goes through, and fails the one named `failing`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, failing: str | None = None) -> None:
        self.seen: list[str] = []
        self.failing = failing
        self._monkeypatch = monkeypatch
        self._resource("project_lock", "lock", "unlock")
        self._resource("open_checkpointer", "checkpointer", "close checkpointer")
        self._call(_opening, "load_config", "config")
        self._call(_opening, "specialist_capabilities", "capabilities")
        self._call(ProviderGate, "__init__", "gate")
        self._call(LeadDispatcher, "__init__", "dispatcher")
        self._call(SessionApp, "__init__", "panel")
        self._call(Session, "__init__", "session")
        self._call(Session, "show_start_summary", "start summary")
        self._call(LeadDispatcher, "dispatch_approved", "dispatch")
        self._call(LeadDispatcher, "cancel_all", "cancel jobs")
        self._call(Session, "session_summary", "session summary")
        self._store()

    def reach(self, stage: str) -> None:
        self.seen.append(stage)
        if stage == self.failing:
            raise StageError(stage)

    def _call(self, owner: Any, name: str, stage: str) -> None:
        original: Callable[..., Any] = getattr(owner, name)

        def reached(*args: Any, **kwargs: Any) -> Any:
            self.reach(stage)
            return original(*args, **kwargs)

        self._monkeypatch.setattr(owner, name, reached)

    def _store(self) -> None:
        reach, seen = self.reach, self.seen

        class RecordedStore(Store):
            """The session's own store; the lock opens another one to recover leads."""

            @override
            @classmethod
            async def open(cls, project_dir: Path, *, redactor: Redactor | None = None) -> Self:
                reach("store")
                return await super().open(project_dir, redactor=redactor)

            @override
            async def close(self) -> None:
                await super().close()
                seen.append("close store")

        self._monkeypatch.setattr(_opening, "Store", RecordedStore)

    def _resource(self, name: str, opening: str, closing: str) -> None:
        original: Callable[..., Any] = getattr(_opening, name)

        @asynccontextmanager
        async def recorded(project: Path) -> AsyncGenerator[Any]:
            self.reach(opening)
            try:
                async with original(project) as resource:
                    yield resource
            finally:
                self.seen.append(closing)

        self._monkeypatch.setattr(_opening, name, recorded)


async def open_and_quit(project: Path, stages: Stages) -> None:
    console, _ = capture_console()
    pipe = Script()
    pipe.send_text("/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
        host=SessionHost(
            driver=pipe.drive(PanelOutput(), console), on_open=lambda _: stages.reach("on_open")
        ),
    )


async def test_a_session_opens_its_parts_in_order_and_closes_them_in_reverse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    stages = Stages(monkeypatch)
    await open_and_quit(project, stages)
    assert stages.seen == OPENING + CLOSING


@pytest.mark.parametrize("failing", OPENING)
async def test_a_failing_stage_closes_what_was_open_and_leaves_the_project_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        await tx.transition_lead(
            VanteId.parse("l1"), LeadTransition(LeadState.APPROVED, Actor.ANALYST)
        )
    reached = OPENING[: OPENING.index(failing) + 1]
    opened = reached[:-1]
    closing = [
        stage
        for stage, needs in zip(
            CLOSING, ["start summary", "on_open", "checkpointer", "store", "lock"], strict=True
        )
        if needs in opened
    ]

    with monkeypatch.context() as patch:
        stages = Stages(patch, failing)
        with pytest.raises(StageError, match=failing):
            await open_and_quit(project, stages)
    assert stages.seen == reached + closing

    async with project_lock(project) as lock, await Store.open(project) as store:
        assert lock.recovered_leads == ()
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.APPROVED


async def test_the_panel_can_ask_for_what_it_shows_before_there_is_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    shown: list[object] = []
    build = SessionApp.__init__

    def build_and_read(self: SessionApp, **parts: Any) -> None:
        build(self, **parts)
        activity = parts["activity"]
        shown.extend([parts["investigation"].policy(), activity.status()])
        shown.extend([activity.queued(), activity.interrupt()])

    monkeypatch.setattr(SessionApp, "__init__", build_and_read)
    await open_and_quit(project, Stages(monkeypatch))
    assert shown == ["off", "", "", False]


async def test_dispatcher_callbacks_work_before_the_session_shows_its_start_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
    approved = replace(lead, state=LeadState.APPROVED)
    finished = FinishedLead(lead=replace(lead, state=LeadState.DONE), proposals=(approved,))
    given: list[DispatchCallbacks] = []
    heard: list[object] = []
    build = LeadDispatcher.__init__

    def build_and_read(
        self: LeadDispatcher, *args: Any, callbacks: DispatchCallbacks, **kwargs: Any
    ) -> None:
        build(self, *args, callbacks=callbacks, **kwargs)
        # These need nothing on screen, so they work as soon as the dispatcher has them.
        assert callbacks.auto_approve is not None
        assert callbacks.auto_approve() is AutoApprovePolicy.OFF
        assert callbacks.on_capabilities is not None
        callbacks.on_capabilities(())
        given.append(callbacks)

    summarize = Session.show_start_summary

    async def call_then_summarize(session: Session, lock: ProjectLock) -> None:
        assert session.state.capabilities == ()
        (callbacks,) = given
        assert callbacks.on_error is not None
        callbacks.on_error(lead.id, RuntimeError("too early"))
        assert callbacks.on_finish is not None
        reported = callbacks.on_finish(finished)
        assert reported is not None
        await reported
        assert callbacks.confirm_pull is not None
        heard.append(await callbacks.confirm_pull("subfinder"))
        await summarize(session, lock)

    async def on_lead_finished(_: Session, result: FinishedLead) -> None:
        heard.append(result)

    started: list[VanteId] = []
    monkeypatch.setattr(LeadDispatcher, "__init__", build_and_read)
    monkeypatch.setattr(LeadDispatcher, "start", lambda _, lead_id: started.append(lead_id))
    monkeypatch.setattr(Session, "show_start_summary", call_then_summarize)
    console, buf = capture_console()
    pipe = Script()
    async with asyncio.timeout(5):
        await run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(
                driver=pipe.drive(Answer(pipe.send_text, "y\n/quit\n", "[Y/n]"), console),
                on_lead_finished=on_lead_finished,
            ),
        )

    assert heard == [finished, True]
    assert started == []  # Only a running session starts what a lead proposed.
    assert "Lead l1 failed to finish: too early" in buf.getvalue()
    assert "Lead l1 (infra-mapper) done" in buf.getvalue()


@pytest.mark.parametrize("unattended", [True, False])
async def test_only_an_attended_session_can_approve_a_provider_even_before_its_start_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unattended: bool
) -> None:
    project = await setup_project(tmp_path)
    use = ProviderUse(
        alias="gateway",
        endpoint="https://gateway.example/v1",
        model="gateway:test",
        purpose="the lead agent",
        source="test",
    )
    cleared: list[bool] = []
    summarize = Session.show_start_summary

    async def clear_then_summarize(session: Session, lock: ProjectLock) -> None:
        try:
            await session.models.gate.clear(use)
        except ProviderNotApproved:
            cleared.append(False)
        else:
            cleared.append(True)
        await summarize(session, lock)

    monkeypatch.setattr(Session, "show_start_summary", clear_then_summarize)
    console, _ = capture_console()
    pipe = Script()
    if unattended:
        pipe.send_text("/quit\n")
    async with asyncio.timeout(5):
        await run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(
                driver=pipe.drive(Answer(pipe.send_text, "y\n/quit\n", "[y/N]"), console),
                unattended=unattended,
            ),
        )
    assert cleared == [not unattended]
