"""What the session shows: messages, replies, thinking, notices and shortcuts."""

import asyncio
import io
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import (
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from rich.console import Console
from session_support import scripted_session, setup_project

from vante import llm
from vante.agents import Surroundings
from vante.error_log import error_log_path, install_error_log
from vante.session import SessionHost, run_session

pytestmark = pytest.mark.usefixtures("session_environment")


async def test_failed_background_task_is_reported_redacted_in_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-bg-failure-key-77777"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    install_error_log()
    project = await setup_project(tmp_path)
    fake = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Done."}),))]
    )
    install_model(monkeypatch, lambda *_: fake)
    callback_failed = asyncio.Event()

    async def exploding_on_finish(_session: Any, _finished: Any) -> None:
        callback_failed.set()
        raise RuntimeError(f"report hook failed with {api_key}")

    console, buf = capture_console()
    pipe = Script()
    session_task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
            host=SessionHost(
                driver=pipe.drive(PanelOutput(), console), on_lead_finished=exploding_on_finish
            ),
        )
    )
    pipe.send_text("/approve l1\n")
    await asyncio.wait_for(callback_failed.wait(), timeout=5.0)
    await asyncio.sleep(0.05)
    pipe.send_text("/quit\n")
    await asyncio.wait_for(session_task, timeout=5.0)

    out = buf.getvalue()
    assert "⎿ Lead l1 failed to finish: report hook failed with [REDACTED:" in out
    assert api_key not in out
    log = error_log_path().read_text()
    assert "Lead l1 failed to finish\nTraceback" in log
    assert "in exploding_on_finish" in log
    assert api_key not in log


async def test_question_mark_on_empty_input_shows_shortcuts_until_the_next_key(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    output = PanelOutput()
    messages: list[str] = []

    async def record(session: Any, text: str) -> None:
        messages.append(text)

    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=pipe.drive(output, capture_console()[0]), on_chat=record),
        )
    )
    try:
        async with asyncio.timeout(4):
            mark = await output.drawn("? for shortcuts")
            pipe.send_text("?")
            mark = await output.drawn("ctrl+d to quit", after=mark)
            pipe.send_text("\x1b")
            mark = await output.drawn("? for shortcuts", after=mark)
            pipe.send_text("?")
            mark = await output.drawn("ctrl+d to quit", after=mark)
            pipe.send_text("?")
            mark = await output.drawn("? for shortcuts", after=mark)
            pipe.send_text("?")
            mark = await output.drawn("ctrl+d to quit", after=mark)
            pipe.send_text("w")
            await output.drawn("? for shortcuts", after=mark)
    finally:
        pipe.send_text("hy?\n/quit\n")
        await asyncio.wait_for(task, 5)
    assert messages == ["why?"]


@pytest.mark.parametrize("no_color", ["", "1"])
async def test_analyst_message_redacts_input_and_reply_drops_theme_colours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_color: str
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)
    buf = io.StringIO()
    console = Console(file=buf, width=64, force_terminal=True, color_system="standard")
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["## Findings"]))
    await scripted_session(
        project, "check sensitive-key\n", ("Worked for", ""), capture=(console, buf)
    )
    out = buf.getvalue()
    assert "sensitive-key" not in out
    line = next(line for line in out.splitlines() if "check " in line)
    assert "[REDACTED:" in line
    heading = next(line for line in out.splitlines() if "Findings" in line)
    if no_color:
        assert "\x1b[" not in line
    # Rich's Markdown theme draws this heading in magenta.
    assert "35m" not in heading


async def test_reply_appends_complete_markdown_blocks_once_after_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    midway: list[str] = []

    class ChatModel(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            for chunk in (
                "**First",
                " block**\n",
                "\n```text\nliteral **stars**\n\nmore sensitive-",
            ):
                yield ChatGenerationChunk(message=AIMessageChunk(content=chunk))
            async with asyncio.timeout(2):
                while "First block" not in buf.getvalue():
                    await asyncio.sleep(0.01)
            midway.append(buf.getvalue())
            yield ChatGenerationChunk(message=AIMessageChunk(content="key\n```\n\n**Done**"))

    install_model(monkeypatch, lambda *_: ChatModel(script=[]))
    await scripted_session(project, "Question\n", ("Worked for", ""), capture=(console, buf))
    assert "• First block" in midway[0]
    assert "literal" not in midway[0]
    out = buf.getvalue()
    assert out.startswith(midway[0])
    assert out.count("First block") == out.count("•") == 1
    assert "literal **stars**" in out
    assert "sensitive-key" not in out
    assert "[REDACTED:" in out
    assert "Done\n\n  Worked for " in out
    assert "**Done**" not in out


@pytest.mark.parametrize("end", ["answer", "error", "interrupt"])
async def test_thinking_disappears_from_the_transcript_after_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setenv("VANTE_THINKING__LEAD", "medium")
    project = await setup_project(tmp_path)
    output = PanelOutput(columns=32)
    console, buf = capture_console()
    release = asyncio.Event()

    class ThinkingModel(ScriptedChatModel):
        """Streams reasoning the way vante's provider model keeps it (`llm.REASONING`)."""

        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="", additional_kwargs={llm.REASONING: "temporary notes"}
                )
            )
            await release.wait()
            if end == "error":
                raise RuntimeError("model failed")
            yield ChatGenerationChunk(message=AIMessageChunk(content="**Answer**"))

    install_model(monkeypatch, lambda *_: ThinkingModel(script=[]))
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
            pipe.send_text("Question\n")
            await output.showing("temporary notes")
            if end == "interrupt":
                pipe.send_text("\x03")
            else:
                release.set()
            marker = {
                "answer": "• Answer",
                "error": "model failed",
                "interrupt": "Chat turn discarded",
            }[end]
            while marker not in buf.getvalue() or "temporary notes" in output.screen():
                await asyncio.sleep(0.01)
    finally:
        release.set()
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 5)
    assert "temporary notes" not in buf.getvalue()
    assert buf.getvalue().count("✻ Thought for") == 1
