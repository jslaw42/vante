"""The saved transcript: each session appends its redacted transcript as plain text to a file
under the investigation's directory."""

import io
import re
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import pytest
from fake_llm import ScriptedChatModel
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from rich.console import Console
from test_session import (
    environment,
    install_model,
    saved_transcript,
    scripted_session,
    setup_project,
)

from vante import llm
from vante.project import INVESTIGATIONS_DIR

__all__ = ["environment"]


def saved(project: Path) -> str:
    return saved_transcript(project).read_text(encoding="utf-8")


async def test_a_session_saves_its_chat_reply_and_timing_as_plain_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path, purpose="Map the perimeter")
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["**Found** one domain."]))
    await scripted_session(project, "Which domains are known?\n", ("Worked for", ""))

    text = saved(project)
    assert "acme · " in text
    assert "Map the perimeter" in text
    assert "\n› Which domains are known?\n\n• Found one domain.\n\n  Worked for " in text
    assert "› /quit" in text
    assert "**" not in text
    assert "\x1b[" not in text


async def test_the_file_gets_the_same_permissions_as_the_input_history(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    await scripted_session(project, "/status\n")

    def mode(path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    assert mode(saved_transcript(project)) == mode(
        project / INVESTIGATIONS_DIR / "acme" / ".history"
    )


async def test_text_the_file_cannot_encode_is_replaced_without_ending_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["Broken \ud800 text."]))
    out = await scripted_session(project, "Question\n", ("Worked for", "/status\n"), ("policy", ""))

    assert "Auto-approve policy: off" in out
    text = saved(project)
    assert "• Broken ? text." in text
    assert "› /status" in text


async def test_each_session_appends_after_a_dated_boundary_and_the_summary_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = await setup_project(tmp_path)
    await scripted_session(project, "/status\n")
    await scripted_session(project, "/leads\n")

    text = saved(project)
    boundary = re.compile(
        r"^=== Session opened \d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4} ===\n", re.M
    )
    before, first, second = boundary.split(text)
    assert before == ""
    assert "› /status" in first
    assert "Auto-approve policy: off" in first
    assert "› /leads" in second
    assert "infra-mapper" in second
    assert first.endswith("› /quit\n\n\n")

    path = saved_transcript(project)
    summaries = capsys.readouterr().out.splitlines()
    assert summaries[1::2] == [f"Transcript saved to {path}"] * 2


async def test_secrets_in_chat_replies_and_notices_are_redacted_in_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", "sensitive-key")
    project = await setup_project(tmp_path)

    turns: list[str] = []

    class LeakyModel(ScriptedChatModel):
        """Echoes the key in its first reply and in the error that fails its second turn."""

        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            turns.append("")
            if len(turns) > 1:
                raise RuntimeError("rejected sensitive-key")
            yield ChatGenerationChunk(message=AIMessageChunk(content="Your key is sensitive-key."))

    install_model(monkeypatch, lambda *_: LeakyModel(script=[]))
    await scripted_session(
        project,
        "check sensitive-key\n",
        ("Worked for", "again\n"),
        ("rejected", ""),
    )

    text = saved(project)
    assert "sensitive-key" not in text
    assert "› check [REDACTED:" in text
    assert "• Your key is [REDACTED:" in text
    assert "Lead agent: rejected [REDACTED:" in text


async def test_reasoning_never_reaches_the_file_but_its_timing_line_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_THINKING__LEAD", "medium")
    project = await setup_project(tmp_path)

    class ThinkingModel(ScriptedChatModel):
        @override
        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="", additional_kwargs={llm.REASONING: "private reasoning notes"}
                )
            )
            yield ChatGenerationChunk(message=AIMessageChunk(content="Answer"))

    install_model(monkeypatch, lambda *_: ThinkingModel(script=[]))
    await scripted_session(project, "Question\n", ("Worked for", ""))

    text = saved(project)
    assert "private reasoning" not in text
    # The notice waits for the streamed reply, as on screen.
    assert re.search(r"^• Answer\n✻ Thought for \d+s\n\n  Worked for \d+s · \d\d:\d\d$", text, re.M)


async def test_a_failed_write_stops_saving_but_never_ends_the_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = await setup_project(tmp_path)
    path = saved_transcript(project)
    path.mkdir()

    buf = io.StringIO()
    wide = Console(file=buf, width=400, no_color=True)
    out = await scripted_session(project, "/status\n", capture=(wide, buf))

    stopped = f"Stopped saving the transcript to {path}: Is a directory"
    assert out.count(stopped) == 1
    assert "Auto-approve policy: off" in out
    assert capsys.readouterr().out.splitlines()[1] == stopped


@pytest.mark.parametrize("prefix", ["", "x" * 92])
def test_the_file_redacts_text_it_is_handed_even_across_a_wrapped_line(
    tmp_path: Path, prefix: str
) -> None:
    from rich.text import Text

    from vante.redaction import register_secret
    from vante.transcript import SavedTranscript

    key_value = "sk0123456789abcdef"
    register_secret("keys.test", key_value)
    path = tmp_path / "transcript.txt"
    transcript = SavedTranscript(path)
    transcript.command_output(Text(prefix + key_value + " tail"))
    transcript.notice(Text(f"notice {key_value}"))

    text = path.read_text(encoding="utf-8")
    assert key_value not in text
    assert key_value not in text.replace("\n", "")
    assert text.count("[REDACTED:") == 2
    assert "tail" in text
