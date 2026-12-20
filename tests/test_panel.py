"""The bottom panel (`vante.panel`): input, questions, footer and shortcuts (ADR-0029)."""

import asyncio
from collections.abc import Iterator

import pytest
from fake_terminal import PanelOutput, create_pipe_input
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import PipeInput

from vante.panel import BottomPanel, format_tokens
from vante.progress import JobProgress
from vante.schema import VanteId
from vante.session import VanteCompleter


@pytest.fixture
def pipe() -> Iterator[PipeInput]:
    with create_pipe_input() as pipe:
        yield pipe


def bottom_panel(
    pipe: PipeInput,
    output: PanelOutput,
    *,
    policy: str = "off",
    progress: JobProgress | None = None,
) -> BottomPanel:
    return BottomPanel(
        history=InMemoryHistory(),
        progress=progress or JobProgress(),
        completer=VanteCompleter(),
        input=pipe,
        output=output,
        model="sonnet",
        investigation="acme",
        policy=lambda: policy,
    )


async def test_footer_shows_model_investigation_policy_tokens_and_counts(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    panel.update_proposed(3)
    panel.add_tokens(12_000)
    panel.add_tokens(400)
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        await output.drawn("0 running · 0 queued · 3 proposed leads · ? for shortcuts")
        pipe.send_text("\n")
        assert await reading == ""
    assert "sonnet · acme · auto: off · 12.4k tokens" in output.text


@pytest.mark.parametrize(
    ("count", "shown"),
    [(0, "0"), (950, "950"), (12_400, "12.4k"), (999_949, "999.9k"), (999_950, "1.0M")],
)
def test_token_totals_are_compact(count: int, shown: str) -> None:
    assert format_tokens(count) == shown


async def test_footer_is_truncated_on_a_narrow_terminal(pipe: PipeInput) -> None:
    output = PanelOutput(columns=30)
    panel = bottom_panel(pipe, output, policy="passive")
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        await output.drawn("0 running · 0 queued")
        pipe.send_text("/quit\n")
        assert await reading == "/quit"
    assert "sonnet · acme · auto: passive" in output.text
    assert "tokens" not in output.text
    assert "shortcuts" not in output.text


async def test_long_input_and_long_questions_wrap(pipe: PipeInput) -> None:
    output = PanelOutput(columns=20)
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        pipe.send_text("a" * 15 + "b" * 15)
        # 20 columns: the prompt and 18 characters, then the remaining 12 on the next row.
        mark = await output.drawn("a" * 15 + "bb")
        await output.drawn("b" * 12, after=mark)
        panel.pause()
        assert await reading is None
        asking = asyncio.create_task(
            panel.ask("dns's image isn't pulled. Pull it now? [Y/n] ", default=True)
        )
        mark = await output.drawn("dns's image isn't")
        await output.drawn("Pull it now?", after=mark)
        pipe.send_text("n\n")
        assert not await asking


async def test_question_replaces_the_input_and_restores_the_draft(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        pipe.send_text("/ap")
        reading = asyncio.create_task(panel.read())
        await output.drawn("/ap")
        panel.pause()
        assert await reading is None
        pipe.send_text("yes\n")  # Typed before the question shows: never consent.
        asking = asyncio.create_task(panel.ask("Pull it now? [Y/n] ", default=True))
        await output.drawn("Pull it now?")
        pipe.send_text("\x03")
        assert not await asking
        pipe.send_text("\t")
        reading = asyncio.create_task(panel.read())
        await output.showing("❯ /approve")
        pipe.send_text("\n")
        assert await reading == "/approve"


@pytest.mark.parametrize(
    ("keys", "default", "answer"),
    [("\n", True, True), ("\n", False, False), ("n\n", True, False), ("y\n", False, True)],
)
async def test_question_answers(pipe: PipeInput, keys: str, default: bool, answer: bool) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        asking = asyncio.create_task(panel.ask("Go on? ", default=default))
        await output.drawn("Go on?")
        pipe.send_text(keys)
        assert await asking is answer


async def test_ctrl_d_at_a_question_is_left_to_the_caller(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        asking = asyncio.create_task(
            panel.ask("Cancel running jobs and quit? [y/N] ", default=False)
        )
        await output.drawn("quit?")
        pipe.send_text("\x04")
        with pytest.raises(EOFError):
            await asking


async def test_matching_commands_are_listed_below_the_input_while_typing(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        pipe.send_text("/le")
        reading = asyncio.create_task(panel.read())
        await output.drawn("List leads")
        pipe.send_text("\x15/quit\n")
        assert await reading == "/quit"


async def test_a_submitted_line_leaves_no_completions_behind(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        pipe.send_text("/approve l1\n")
        assert await panel.read() == "/approve l1"
        reading = asyncio.create_task(panel.read())
        await asyncio.sleep(0.2)
        await output.showing("? for shortcuts")
        pipe.send_text("/quit\n")
        assert await reading == "/quit"


@pytest.mark.parametrize(("no_color", "coloured"), [("", True), ("1", False)])
async def test_accent_colour_respects_no_color(
    pipe: PipeInput, monkeypatch: pytest.MonkeyPatch, no_color: str, coloured: bool
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        await output.drawn("? for shortcuts")
        pipe.send_text("\n")
        await reading
    assert ("ansicyan" in output.colours) is coloured
    assert ("243040" in output.backgrounds) is coloured


async def test_transcript_starts_at_top_with_framed_input_at_bottom(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    panel.open()
    output.write("Header\r\nMessage\r\n")
    assert output.last_content_row() == 1
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        await output.showing("? for shortcuts")
        rows = output.screen().splitlines()
        assert rows[:2] == ["Header", "Message"]
        assert rows[-5:-2] == ["─" * output.columns, "❯", "─" * output.columns]
        assert output.last_content_row() == output.get_size().rows - 1
        pipe.send_text("\n")
        await reading


async def test_footer_stays_at_bottom_after_completions_close(pipe: PipeInput) -> None:
    output = PanelOutput()
    panel = bottom_panel(pipe, output)
    panel.open()
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        await output.showing("? for shortcuts")
        pipe.send_text("/")
        await output.showing("/approve")
        bottom = output.last_content_row()
        pipe.send_text("\x15")
        await output.showing("? for shortcuts")
        row = output.last_content_row()
        pipe.send_text("\n")
        await reading
    assert row == bottom


async def test_shortcuts_wrap_on_narrow_terminals(pipe: PipeInput) -> None:
    output = PanelOutput(columns=32)
    panel = bottom_panel(pipe, output)
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        pipe.send_text("?")
        await output.showing("ctrl+d")
        pipe.send_text("\n")
        await reading


async def test_ctrl_j_expands_and_collapses_jobs_without_submitting_the_draft(
    pipe: PipeInput,
) -> None:
    output = PanelOutput()
    progress = JobProgress()
    panel = bottom_panel(pipe, output, progress=progress)
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        pipe.send_text("draft")
        await output.showing("❯ draft")
        for number in range(1, 6):
            progress.queue(VanteId.parse(f"l{number}"))
        await output.showing("+2 more · ctrl+j to expand")
        assert "⎿ l3 · queued" in output.screen()
        assert "l4" not in output.screen()
        await output.showing("0 running · 5 queued")
        pipe.send_bytes(b"\x0a")
        await output.showing("⎿ l5 · queued")
        await output.showing("ctrl+j to collapse")
        pipe.send_bytes(b"\x0a")
        await output.showing("+2 more · ctrl+j to expand")
        pipe.send_text(" intact\r")
        assert await reading == "draft intact"


async def test_thinking_keeps_three_rows_and_isolates_concurrent_jobs(
    pipe: PipeInput, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    output = PanelOutput(columns=20)
    panel = bottom_panel(pipe, output)
    panel.thinking("l1", "job one")
    panel.thinking("lead", "old\nfirst\nsecond\nthird")
    panel.thinking("l2", "job two")
    async with asyncio.timeout(4):
        reading = asyncio.create_task(panel.read())
        await output.showing("third")
        assert "first" in output.screen()
        assert "old" not in output.screen()
        assert "job" not in output.screen()
        panel.thinking("lead", None)
        await output.showing("l1 · job one")
        assert "third" not in output.screen()
        panel.thinking("l1", None)
        await output.showing("l2 · job two")
        panel.thinking("l2", None)
        pipe.send_text("ready")
        await output.showing("ready")
        assert "job two" not in output.screen()
        pipe.send_text("\n")
        assert await reading == "ready"
    assert not output.colours
