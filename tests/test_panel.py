"""The bottom panel's input and footer, driven headlessly (ADR-0036)."""

import asyncio

import pytest
from panel_support import CURSOR, background, backgrounds, colours, marked, panel, rows
from rich.text import Text
from textual import events
from textual.widgets import Static

from vante.panel import format_tokens
from vante.progress import JobProgress
from vante.schema import VanteId
from vante.transcript import BusyIndicator


async def test_history_and_keys() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(3):
        reading = asyncio.create_task(app.read())
        await pilot.press("h", "i", "enter")
        assert await reading == "hi"
        reading = asyncio.create_task(app.read())
        await pilot.press("up", "home", "a", "end", "b", "enter")
        assert await reading == "ahib"


async def test_filled_input_aligned_footer_jobs_and_shortcuts() -> None:
    progress = JobProgress()
    app = panel(progress)
    app.add_tokens(12400)
    app.update_proposed(3)
    async with app.run_test(size=(80, 40)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.pause()
        assert rows(app, "editor").split("\n") == [
            "",
            "❯ Ask about this investigation, or type / for commands",
            "",
        ]
        assert rows(app, "footer").splitlines() == [
            "  sonnet · acme · auto: off · 12.4k tokens",
            "  0 running · 0 queued · 3 proposed leads · ? for shortcuts",
        ]
        assert app.query_one("#footer").region.bottom == 40
        assert all("─" not in rows(app, slot.id) for slot in app.query(Static) if slot.id)
        await pilot.press("?")
        assert all(line.startswith("  ") for line in rows(app, "footer").splitlines())
        # Three lines, each fitting 80 columns beside the indent.
        assert len(rows(app, "footer").splitlines()) == 3
        assert "ctrl+d to quit" in rows(app, "footer")
        assert "option/shift-drag to select" in rows(app, "footer")
        assert "ctrl+f to find" in rows(app, "footer")
        assert "@ for entities · $ for leads" in rows(app, "footer")
        await pilot.press("d")
        for number in range(1, 6):
            progress.queue(VanteId.parse(f"l{number}"))
        await pilot.pause()
        assert "5 queued" in rows(app, "footer")
        await pilot.press("ctrl+q", "enter")
        assert await reading == "d"


async def test_narrow_terminal_and_thinking() -> None:
    activity = "✻ Thinking… 1s"
    app = panel(status=lambda: activity)
    async with app.run_test(size=(20, 28)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        app.thinking("l1", "job one")
        app.thinking("lead", "old\nfirst\nsecond\nthird")
        await pilot.pause()
        busy = str(app.transcript.query_one(BusyIndicator).content)
        assert busy == "✻ Thinking… 1s\nfirst\nsecond\nthird"
        app.thinking("lead", None)
        activity = ""
        await pilot.press("?")
        assert "ctrl+d" in rows(app, "footer")
        assert not app.transcript.query(BusyIndicator)
        app.post_message(events.Paste("a" * 30))
        await pilot.pause()
        assert rows(app, "editor") == "\n❯ " + "a" * 17 + "\n  " + "a" * 13 + "\n"
        assert "tokens" not in rows(app, "footer")
        assert len(rows(app, "footer").splitlines()) == 2
        app.pause()
        assert await reading is None
        asking = asyncio.create_task(app.ask("A long question to answer? [Y/n] ", default=True))
        await pilot.pause()
        assert "answer?" in rows(app, "editor")
        await pilot.press("ctrl+d")
        with pytest.raises(EOFError):
            await asking


@pytest.mark.parametrize("no_color", ["", "1"])
async def test_shading_and_palette(monkeypatch: pytest.MonkeyPatch, no_color: str) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    app = panel()
    async with app.run_test() as pilot:
        app.transcript.analyst_message(Text("hello"))
        reading = asyncio.create_task(app.read())
        await pilot.pause()
        assert app.native_ansi_color
        assert app.no_color == bool(no_color)
        message = {"default" if no_color else "#363636"}
        shade = {"default"} if no_color else {"#2c2c2c", CURSOR}
        assert backgrounds(app.query_one(".analyst")) == message
        assert backgrounds(app.query_one("#editor")) == shade
        assert marked(app.query_one("#editor"), "reverse") == (["A"] if no_color else [])
        if no_color:
            assert "─" * 80 in rows(app, "editor")
        else:
            assert "─" not in rows(app, "editor")
        await pilot.press("ctrl+c")
        assert await reading is None
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        await pilot.pause()
        assert backgrounds(app.query_one("#editor")) == shade
        edge = "─" * 80 if no_color else ""
        assert rows(app, "editor").split("\n") == [edge, "Pull? [Y/n]", edge]
        await pilot.press("n", "enter")
        assert not await asking


async def test_empty_input_shows_a_placeholder_until_the_analyst_types() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.pause()
        editor = app.query_one("#editor")
        assert rows(app, "editor").strip() == (
            "❯ Ask about this investigation, or type / for commands"
        )
        assert backgrounds(editor) == {"#2c2c2c", CURSOR}
        assert colours(editor, 1) == [
            ("❯", "#969696"),
            ("A", "#2c2c2c"),
            ("sk about this investigation, or type / for commands", "#969696"),
        ]
        await pilot.press("h", "i")
        assert colours(editor, 1) == [("❯", "#969696"), ("hi", "#ffffff")]
        await pilot.press("backspace", "backspace")
        assert "Ask about" in rows(app, "editor")
        await pilot.resize_terminal(20, 24)
        await pilot.pause()
        assert rows(app, "editor").split("\n") == ["", "❯ Ask about this in…", ""]
        await pilot.press("enter")
        assert await reading == ""


async def test_wrapped_rows_line_up_with_the_text_after_the_prompt() -> None:
    app = panel()
    async with app.run_test(size=(24, 40)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        app.post_message(events.Paste("Stet clita kasd gubergren rebum " + "x" * 30))
        await pilot.pause()
        assert rows(app, "editor").split("\n") == [
            "",
            "❯ Stet clita kasd",
            "  gubergren rebum",
            "  " + "x" * 21,
            "  " + "x" * 9,
            "",
        ]
        await pilot.press("enter")
        app.transcript.analyst_message(Text(await reading or ""))
        await pilot.pause()
        message = app.transcript.entries[-1]
        strips = message.render_lines(message.region.reset_offset)
        assert [strip.text.rstrip() for strip in strips] == [
            "",
            "› Stet clita kasd",
            "  gubergren rebum",
            "  " + "x" * 22,
            "  " + "x" * 8,
            "",
        ]


@pytest.mark.parametrize(
    ("draft", "shown"),
    [
        ("page one\x0cpage two\x07 end", ["❯ page one page two", "  end"]),
        ("a\tb\tc\td\te\tf\tg\th\ti\tj", ["❯ a b c d e f g h i", "  j"]),
        ("aaaaaaaaa bbbbbb.  Next one", ["❯ aaaaaaaaa bbbbbb.", "  Next one"]),
        ("x" * 17, ["❯ " + "x" * 17]),
    ],
    ids=["control characters", "tabs", "two spaces at a wrap", "a full last row"],
)
async def test_unusual_drafts_stay_aligned_and_arrive_unchanged(
    draft: str, shown: list[str]
) -> None:
    app = panel()
    async with app.run_test(size=(20, 30)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        app.post_message(events.Paste(draft))
        await pilot.pause()
        assert rows(app, "editor").split("\n") == ["", *shown, ""]
        await pilot.press("enter")
        assert await reading == draft


async def test_the_cursor_stays_visible_everywhere_in_a_wrapped_draft() -> None:
    draft = "ab  cd" + " " * 25 + "日本語" * 5 + " end "
    app = panel()
    async with app.run_test(size=(16, 40)) as pilot, asyncio.timeout(20):
        reading = asyncio.create_task(app.read())
        app.post_message(events.Paste(draft))
        await pilot.pause()
        under_cursor = ""
        for position in range(len(draft), -1, -1):
            # The input is redrawn in the same step that moves the cursor. What it shows can't tell
            # when: on spaces past the edge, the cursor stays in the last column.
            while app._editor.cursor_position != position:
                await asyncio.sleep(0.001)
            editor = app.query_one("#editor")
            under_cursor += "".join(
                segment.text
                for strip in editor.render_lines(editor.region.reset_offset)
                for segment in strip
                if background(segment) == CURSOR
            )
            app.post_message(events.Key("left", None))
        assert under_cursor == (draft + " ")[::-1]
        await pilot.press("enter")
        assert await reading == draft


async def test_short_terminal_drops_padding() -> None:
    app = panel()
    async with app.run_test(size=(40, 7)) as pilot, asyncio.timeout(3):
        reading = asyncio.create_task(app.read())
        await pilot.pause()
        assert rows(app, "editor") == "❯ Ask about this investigation, or type…"
        app.pause()
        assert await reading is None


@pytest.mark.parametrize(
    ("count", "shown"),
    [(0, "0"), (950, "950"), (12_400, "12.4k"), (999_949, "999.9k"), (999_950, "1.0M")],
)
def test_token_totals_are_compact(count: int, shown: str) -> None:
    assert format_tokens(count) == shown


async def test_long_draft_follows_cursor() -> None:
    app = panel()
    async with app.run_test(size=(20, 12)) as pilot, asyncio.timeout(4):
        reading = asyncio.create_task(app.read())
        app.post_message(events.Paste("start " + "x" * 200 + " tail"))
        await pilot.pause()
        assert "tail" in rows(app, "editor")
        await pilot.press("home")
        assert "start" in rows(app, "editor")
        await pilot.press("end", "ctrl+w", "enter")
        assert await reading == "start " + "x" * 200 + " "
