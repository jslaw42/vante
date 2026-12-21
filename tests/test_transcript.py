"""The transcript's entries: streamed replies, whatever the provider's chunk boundaries, and the
session header."""

import io
from dataclasses import dataclass, field

import pytest
from rich.console import Console, RenderableType
from rich.markdown import Markdown
from rich.text import Text
from test_panel import panel
from textual.widgets import Static

from vante.transcript import Reply, session_header


async def render(*chunks: str) -> str:
    output = io.StringIO()
    console = Console(file=output, width=80)
    app = panel()
    async with app.run_test():
        reply = Reply(app.transcript)
        for chunk in chunks:
            reply.feed(chunk)
        reply.flush()
        for entry in app.transcript.query(Static):
            console.print(entry.content)
    return output.getvalue()


def render_header(
    *,
    width: int = 100,
    version: str = "0.1.0",
    project: str = "acme-corp",
    investigation: str = "perimeter",
    model: str = "openai/gpt-4o",
    purpose: str = "",
    models: tuple[str, ...] = (),
    disabled_specialists: int = 0,
) -> str:
    output = io.StringIO()
    console = Console(file=output, width=width, height=40, no_color=True)
    banner = session_header(
        version=version,
        project=project,
        investigation=investigation,
        model=model,
        purpose=purpose,
        models=models,
        disabled_specialists=disabled_specialists,
    )
    console.print(banner)
    return output.getvalue()


@dataclass
class RecordingTranscript:
    """Keeps each transcript entry with its kind instead of rendering it."""

    width: int = 80
    entries: list[tuple[str, object]] = field(default_factory=list)

    def header(self, banner: RenderableType) -> None:
        self.entries.append(("header", banner))

    def analyst_message(self, message: Text, *, command: bool) -> None:
        self.entries.append(("command" if command else "analyst message", message.plain))

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        self.entries.append(("reply", (block.markup, first)))
        return True

    def notice(self, line: RenderableType) -> None:
        self.entries.append(("notice", line))

    def command_output(self, renderable: RenderableType) -> None:
        self.entries.append(("command output", renderable))

    def turn_timing(self, line: RenderableType) -> None:
        self.entries.append(("turn timing", line))


def test_streamed_reply_reaches_the_transcript_as_finished_markdown_blocks() -> None:
    transcript = RecordingTranscript()
    reply = Reply(transcript)
    for chunk in ["# Find", "ings\n\nTwo hosts ", "answer.\n\n- a\n", "- b"]:
        reply.feed(chunk)
    reply.flush()

    assert transcript.entries == [
        ("reply", ("# Findings\n", True)),
        ("reply", ("\nTwo hosts answer.\n\n", False)),
        ("reply", ("- a\n- b", False)),
    ]


@pytest.mark.parametrize("definition_first", [False, True])
async def test_reference_links_can_cross_blocks(definition_first: bool) -> None:
    parts = ["[source][1]\n\n", "[1]: https://example.org\n\n"]
    if definition_first:
        parts.reverse()
    assert await render(*parts) == "● source (https://example.org)\n"


async def test_paragraph_spacing_is_independent_of_chunk_boundaries() -> None:
    text = "first\n\nsecond\n\nthird"
    assert await render(text) == await render(*text) == "● first\n  \n  second\n  \n  third\n"


async def test_invisible_response_does_not_consume_the_marker() -> None:
    app = panel()
    async with app.run_test():
        reply = Reply(app.transcript)
        reply.feed("[1]: https://example.org\n")
        reply.flush()
        reply.feed("Visible")
        reply.flush()
        entry = app.transcript.query_one(Static)
        output = io.StringIO()
        Console(file=output).print(entry.content)
        assert output.getvalue() == "● Visible\n"


def test_session_header_places_logo_left_of_version_and_project_model() -> None:
    out = render_header()
    lines = out.splitlines()

    assert len(lines) == 10
    assert lines[0].startswith("    ___     ")
    assert lines[4].startswith("/:/__/  ___ ")
    assert lines[5].startswith("|:|  | /\\__\\")
    assert lines[9].startswith("  ~~~~      ")

    right_lines = [line[15:].strip() for line in lines if line[15:].strip()]
    assert right_lines == [
        "vante 0.1.0",
        "acme-corp / perimeter · openai/gpt-4o",
    ]


def test_session_header_stacks_purpose_models_and_disabled_specialists_beside_logo() -> None:
    out = render_header(
        purpose="Check external attack surface",
        models=(
            "home:small for lead, report · on this machine, direct",
            "other:big for specialist · on this machine, direct · needs approval",
        ),
        disabled_specialists=2,
    )
    lines = out.splitlines()

    assert len(lines) == 10
    right = [line[15:].rstrip() for line in lines]
    start = right.index("vante 0.1.0")
    assert right[start : start + 7] == [
        "vante 0.1.0",
        "acme-corp / perimeter · openai/gpt-4o",
        "",
        "Purpose: Check external attack surface",
        "Models: home:small for lead, report · on this machine, direct",
        "        other:big for specialist · on this machine, direct · needs approval",
        "2 specialists disabled · /status for details",
    ]


def test_session_header_uses_singular_noun_for_one_disabled_specialist() -> None:
    out = render_header(disabled_specialists=1)
    assert "1 specialist disabled · /status for details" in out


def test_session_header_wraps_long_text_without_breaking_logo_on_narrow_terminals() -> None:
    out = render_header(
        width=52,
        purpose="Check the full external attack surface across every subsidiary",
        models=("openai/gpt-4o for lead, specialist · remote, through direct",),
    )
    lines = out.splitlines()

    assert lines[0].startswith("    ___     ")
    assert lines[5].startswith("|:|  | /\\__\\")
    assert lines[9].startswith("  ~~~~      ")
    assert "vante 0.1.0" in out
    assert "subsidiary" in out
