"""Questions during a session: pulling images and quitting."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    FOUND_WWW,
    REGISTRY_FIXTURES,
    SUBFINDER_IMAGE,
    fixture_registry,
)
from fake_terminal import PanelOutput, PullAnswer, Script, capture_console, type_while_drawing
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from session_support import saved_transcript, setup_project

from vante.adapters.registry import load_registry
from vante.agents import Surroundings
from vante.config import ModelRole
from vante.project import (
    INVESTIGATIONS_DIR,
    project_lock,
)
from vante.schema import (
    VanteId,
)
from vante.session import SessionHost, run_session
from vante.store import Actor, LeadState, LeadTransition, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.mark.parametrize("confirm", ["y\n", "\x04"], ids=["yes", "ctrl-d"])
async def test_quit_and_ctrl_d_with_running_job_ask_first_and_cancel_on_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    confirm: str,
) -> None:
    """AC #2: /quit (or Ctrl-D) with running job asks, cancels on confirm, lead -> approved."""
    project = await setup_project(tmp_path)
    container_started = asyncio.Event()

    class NotifyingCli(FakeContainerCli):
        @override
        async def run(self, args: Any, *, stdin: bytes, env: Any = None) -> Any:
            proc = await super().run(args, stdin=stdin, env=env)
            container_started.set()
            return proc

    containers = NotifyingCli(hangs=True)
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Never reached."}),)),
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    console, buf = capture_console()

    pipe = Script()
    output = PanelOutput()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(), containers=containers, transport=dns_transport()
            ),
            host=SessionHost(driver=pipe.drive(output, console)),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(container_started.wait(), timeout=5.0)
    pipe.send_text("/jobs\n")
    # /quit with running job -> say 'n' -> still running; then Ctrl-C cancels input only;
    # then Ctrl-D -> 'y' or Ctrl-D again -> cancels running job and exits!
    pipe.send_text(f"/quit\nn\n/jobs\npartial input\x03\x04{confirm}")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "1 running · 0 queued" in output.text
    assert "15 tokens" in output.text
    assert "Cancel running jobs and quit? [y/N]" in output.text
    assert "running" in out
    assert len(containers.kills) >= 1
    # The summary reads the backlog after the cancelled lead went back to approved.
    assert capsys.readouterr().out == (
        "acme · 15 session tokens · 0 proposed leads · 0 proposed claims in the project\n"
        f"Transcript saved to {saved_transcript(project)}\n"
    )

    # WAL is checkpointed and confirmation answers didn't pollute REPL history.
    wal = project / "vante.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    history_text = (project / "investigations" / "acme" / ".history").read_text(encoding="utf-8")
    assert "+/approve l1" in history_text
    assert "+y\n" not in history_text

    # Lock is released (we can acquire it immediately), lead back to approved.
    async with project_lock(project):
        pass
    async with await Store.open(project) as store:
        lead = await store.get_lead(VanteId.parse("l1"))
        assert lead.state is LeadState.APPROVED


@pytest.mark.parametrize("answer", ["yes", "no", ""])
async def test_auto_approved_lead_asks_before_pulling_and_runs_without_recording_consent(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    lock = tmp_path / "images.lock"
    lock.write_text(
        (REGISTRY_FIXTURES / "images.lock").read_text()
        + "\n[sizes.subfinder]\namd64 = 12000000\narm64 = 34500000\n"
    )
    registry = load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)
    cli = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    project = await setup_project(tmp_path, containers=cli)
    async with await Store.open(project) as store, store.write() as tx:
        await tx.transition_lead(
            VanteId.parse("l1"), LeadTransition(LeadState.APPROVED, Actor.AUTO_APPROVE)
        )
    model = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Mapped."}),)),
        ]
    )
    models = iter(
        [
            model,
            ScriptedChatModel(
                script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
            ),
        ]
    )
    agent = ScriptedChatModel(script=["Mapped.", "First brief.", "Done.", "Updated brief."])
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else next(models))
    console, buf = capture_console()
    pipe = Script()

    def answer_after_prompt(data: str) -> None:
        assert not cli.pulls
        pipe.send_text(data)

    output = PullAnswer(answer_after_prompt, answer)
    states: list[tuple[str, ...]] = []

    async def done(session: Any, result: Any) -> None:
        caps = next(c for c in session.state.capabilities if c.specialist.name == "infra-mapper")
        states.append(tuple(a.name for a in caps.proposing_allowlist))
        if answer == "no" and len(states) == 1:
            cli.missing_images.clear()  # vante tools pull in another terminal
            pipe.send_text("/run infra-mapper e1\n")
            return
        pipe.send_text("/quit\n")

    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=registry, containers=cli),
            host=SessionHost(driver=pipe.drive(output, console), on_lead_finished=done),
        ),
        timeout=5,
    )
    assert "subfinder's image isn't pulled (≈34.5 MB). Pull it now? [Y/n]" in output.text
    if answer == "no":
        assert states == [("dns", "crtsh", "rdap"), ("dns", "subfinder", "crtsh", "rdap")]
        assert not cli.pulls
        assert not cli.runs
    else:
        assert cli.pulls == [SUBFINDER_IMAGE]
        assert len(cli.runs) == 1
        args = cli.runs[0].args
        assert args[args.index("--pull") + 1] == "never"
    assert "⎿ Lead l1 (infra-mapper) done" in buf.getvalue()
    assert (
        f"+{answer}"
        not in (project / INVESTIGATIONS_DIR / "acme" / ".history").read_text().splitlines()
    )


async def test_questions_that_arrive_together_each_wait_for_their_own_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=[]))
    project = await setup_project(tmp_path)
    pipe = Script()
    output = PanelOutput()
    answers: list[bool] = []

    async def start(session: Any, text: str) -> None:
        answers.extend(
            await asyncio.gather(
                session.questions.ask("First? [y/N] ", default=False),
                session.questions.ask("Second? [y/N] ", default=False),
            )
        )

    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=pipe.drive(output, capture_console()[0]), on_chat=start),
        )
    )
    pipe.send_text("start\n")
    async with asyncio.timeout(5):
        for question in ("First?", "Second?"):
            await output.drawn(question)
            await output.showing(question)
            pipe.send_text("y\n")
        while not answers:
            await asyncio.sleep(0.01)
        pipe.send_text("/quit\n")
        await task

    assert answers == [True, True]


@pytest.mark.parametrize("during_render", [False, True])
async def test_extra_enter_after_quit_confirmation_cannot_consent_to_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_render: bool
) -> None:
    install_model(
        monkeypatch,
        lambda *_: ScriptedChatModel(
            script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
        ),
    )
    cli = FakeContainerCli(missing_images={SUBFINDER_IMAGE})
    project = await setup_project(tmp_path, containers=cli)
    console, buf = capture_console()
    pipe = Script()

    class QuitThenPull(PullAnswer):
        @override
        def write(self, data: str) -> None:
            before = self.text
            super().write(data)
            if "[y/N]" in self.text and "[y/N]" not in before:
                pipe.send_text("n\n" if during_render else "n\n\n")

    output = QuitThenPull(pipe.send_text, "n")
    if during_render:
        type_while_drawing(monkeypatch, pipe, "isn't pulled", "\n")

    async def start(session: Any, text: str) -> None:
        await session.handle_line("/approve l1")
        await session.handle_line("/quit")
        await session.dispatcher.drain()
        pipe.send_text("/quit\n")

    pipe.send_text("start\n")
    await asyncio.wait_for(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=cli),
            host=SessionHost(driver=pipe.drive(output, console), on_chat=start),
        ),
        timeout=5,
    )

    assert "Staying in session." in buf.getvalue()
    assert output.answered
    assert not cli.pulls


async def test_pull_question_waits_for_streamed_chat_to_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await setup_project(tmp_path)
    streaming = asyncio.Event()
    checked = asyncio.Event()

    class DelayedImageCheck(FakeContainerCli):
        @override
        async def has_image(self, reference: str) -> bool:
            # Let startup inspect the image. Hold the lead's check until mid-reply.
            if reference == SUBFINDER_IMAGE and reference in self.inspected:
                await streaming.wait()
                checked.set()
            return await super().has_image(reference)

    class ChatModel(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            yield ChatGenerationChunk(message=AIMessageChunk(content="First "))
            streaming.set()
            await checked.wait()
            # Give an unguarded prompt time to render before the final chunk.
            await asyncio.sleep(0.1)
            yield ChatGenerationChunk(message=AIMessageChunk(content="second."))

    cli = DelayedImageCheck(missing_images={SUBFINDER_IMAGE})
    agent = ChatModel(script=["Reported.", "Brief."])
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda role, *_: agent if role is ModelRole.LEAD else specialist)
    console, buf = capture_console()
    at_question: list[str] = []
    pipe = Script()

    def decline(data: str) -> None:
        at_question.append(buf.getvalue())
        pipe.send_text(data)

    async def done(*_: Any) -> None:
        pipe.send_text("/quit\n")

    pipe.send_text("/approve l1\nQuestion\n")
    async with asyncio.timeout(5):
        await run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=cli),
            host=SessionHost(
                driver=pipe.drive(PullAnswer(decline, "n"), console), on_lead_finished=done
            ),
        )
    assert len(at_question) == 1
    assert "• First second." in at_question[0].splitlines()
    assert not cli.pulls
