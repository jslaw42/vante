"""The turn loop: queued messages, interrupts and reports that wait for chat."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from session_support import set_event, setup_project

from vante.agents import Surroundings
from vante.config import ModelRole
from vante.project import (
    INVESTIGATIONS_DIR,
)
from vante.schema import (
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_reports_wait_for_foreground_chat_and_print_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    output = PanelOutput()
    finished = asyncio.Event()
    release = asyncio.Event()
    streaming = asyncio.Event()

    class SpecialistModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await streaming.wait()
            await output.showing("1 running")
            return await super()._agenerate(*args, **kwargs)

    class ChatModel(ScriptedChatModel):
        chatted: bool = False

        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            if args[0][-1].content == "Follow up":
                yield ChatGenerationChunk(message=AIMessageChunk(content="Follow-up answer."))
                return
            if self.chatted:  # the report turn: its scripted answer, in one chunk
                result = await self._agenerate(*args, **kwargs)
                yield ChatGenerationChunk(
                    message=AIMessageChunk(content=result.generations[0].message.content)
                )
                return
            self.chatted = True
            yield ChatGenerationChunk(message=AIMessageChunk(content="Chat "))
            streaming.set()
            await release.wait()
            yield ChatGenerationChunk(message=AIMessageChunk(content="complete."))

    specialist = SpecialistModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    agent = ChatModel(script=["Report delivered.", "Updated brief."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else specialist)

    pipe = Script()
    pipe.send_text("/approve l1\nQuestion\nFollow up\n")
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(
                driver=pipe.drive(output, console), on_lead_finished=lambda *_: set_event(finished)
            ),
        )
    )
    try:
        async with asyncio.timeout(5):
            await finished.wait()
            await output.showing("0 running · 0 queued")
            assert "Thinking…" in output.screen()
            # The lead agent is still busy with the chat, so it hasn't reported on l1.
            assert "✓ l1 infra-mapper" in output.screen()
            assert "Lead l1" not in buf.getvalue()
            release.set()
            while buf.getvalue().count("Worked for") < 4:
                await asyncio.sleep(0.01)
            while "l1 infra-mapper" in output.screen():
                await asyncio.sleep(0.01)
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    out = buf.getvalue()
    assert "Chat complete.\n⎿ Lead l1 (infra-mapper) done.\n" in out
    assert out.index("Chat complete.") < out.index("Report delivered.")
    assert out.count("Report delivered.") == 1
    assert (
        out.index("Report delivered.") < out.index("› Follow up") < out.index("Follow-up answer.")
    )


@pytest.mark.parametrize("passive", [False, True])
async def test_ctrl_c_discards_only_chat_keeps_history_and_proposal(
    tmp_path: Path,
    passive: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)

    interrupt = asyncio.Event()
    interrupted = False

    class InterruptingModel(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal interrupted
            if len(self.calls) == 2 and not interrupted:
                interrupted = True
                interrupt.set()
                await asyncio.sleep(0.1)
            return await super()._agenerate(*args, **kwargs)

    model = InterruptingModel(
        script=[
            "Saved answer.",
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": ["e1"],
                            "rationale": "Keep this proposal.",
                        },
                    ),
                )
            ),
            "Next answer.",
        ]
    )

    class WaitingSpecialist(ScriptedChatModel):
        @override
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.Event().wait()

    specialist = WaitingSpecialist(script=[])
    install_model(monkeypatch, lambda role, *_: model if role is ModelRole.LEAD else specialist)
    policy = "/auto passive\n" if passive else ""
    console, buf = capture_console()
    pipe = Script()
    async with asyncio.timeout(6):
        task = asyncio.create_task(
            run_session(
                project,
                "acme",
                surroundings=Surroundings(
                    registry=fixture_registry(), containers=FakeContainerCli()
                ),
                host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
            )
        )
        pipe.send_text(policy + "First\nDiscard this\n")
        await interrupt.wait()
        pipe.send_text("\x03")
        while "Chat turn discarded." not in buf.getvalue():
            await asyncio.sleep(0.01)
        pipe.send_text("/jobs\nTry again\n")
        while "Next answer." not in buf.getvalue():
            await asyncio.sleep(0.01)
        pipe.send_text("/quit\ny\n")
        await task
    out = buf.getvalue()
    assert "No jobs running." in out
    assert "discarded" in out.lower()
    assert "Next answer." in out
    messages = [m.content for m in model.calls[-1].messages]
    assert "Saved answer." in messages
    assert "Discard this" not in messages
    assert "Try again" in messages
    assert "Discard this" in (project / INVESTIGATIONS_DIR / "acme" / ".history").read_text()
    async with await Store.open(project) as store:
        proposal = await store.get_lead(VanteId.parse("l2"))
        assert proposal.rationale == "Keep this proposal."
        assert proposal.state is LeadState.PROPOSED


async def test_live_commands_and_queued_chat_preserve_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)
    output = PanelOutput()
    console, buf = capture_console()
    release = asyncio.Event()
    messages: list[str] = []

    async def chat(_: Any, message: str) -> None:
        messages.append(message)
        await release.wait()

    async with asyncio.timeout(5):
        pipe = Script()
        task = asyncio.create_task(
            run_session(
                project,
                "acme",
                surroundings=Surroundings(
                    registry=fixture_registry(), containers=FakeContainerCli()
                ),
                host=SessionHost(driver=pipe.drive(output, console), on_chat=chat),
            )
        )
        try:
            pipe.send_text("first\n")
            await output.showing("Thinking…")
            pipe.send_text("second sensitive-key\nthird\n/jobs\ndraft")
            await output.showing("queued: second [REDACTED:")
            await output.showing("❯ draft")
            assert "sensitive-key" not in output.screen()
            assert "No jobs running." in buf.getvalue()
            assert messages == ["first"]
            release.set()
            while buf.getvalue().count("Worked for") < 3:
                await asyncio.sleep(0.01)
            assert messages == ["first", "second sensitive-key", "third"]
            await output.showing("❯ draft")
        finally:
            release.set()
            pipe.send_text("\x03/quit\n")
            await task


@pytest.mark.parametrize("interrupt", ["\x1b", "\x03"], ids=["esc", "ctrl-c"])
async def test_interrupt_chat_with_queued_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    project = await setup_project(tmp_path)
    output = PanelOutput()
    console, buf = capture_console()
    started = asyncio.Event()

    class BlockOnce(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            if not started.is_set():
                yield ChatGenerationChunk(message=AIMessageChunk(content="Partial reply. " * 32))
                started.set()
                await asyncio.Event().wait()
            result = await super()._agenerate(*args, **kwargs)
            yield ChatGenerationChunk(message=AIMessageChunk(content=result.generations[0].text))

    model = BlockOnce(script=["Kept."])
    install_model(monkeypatch, lambda *_: model)
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=pipe.drive(output, console)),
        )
    )
    try:
        async with asyncio.timeout(5):
            pipe.send_text("discard me\n")
            await started.wait()
            pipe.send_text("keep me\n/jobs\ndraft\x1b")
            await output.showing("Thinking… 1s")
            assert "❯ draft" in output.screen()
            assert "No jobs running." in buf.getvalue()
            pipe.send_text("\x15" + interrupt)
            while "Worked for" not in buf.getvalue():
                await asyncio.sleep(0.01)
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    assert "Kept." in buf.getvalue()
    assert buf.getvalue().count("Chat turn discarded.") == 1
    assert buf.getvalue().count("Worked for") == 1
    assert "discard me" not in [m.content for m in model.calls[-1].messages]


async def test_quit_cancels_chat_and_drops_unsent_messages(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    output = PanelOutput()
    console, buf = capture_console()
    messages: list[str] = []
    stopped = asyncio.Event()

    async def chat(_: Any, text: str) -> None:
        messages.append(text)
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=pipe.drive(output, console), on_chat=chat),
        )
    )
    try:
        pipe.send_text("first\nsecond\n")
        await asyncio.wait_for(output.showing("queued: second"), 5)
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    assert stopped.is_set()
    assert messages == ["first"]
    assert "Worked for" not in buf.getvalue()
