"""Headless session tests (ADR-0036)."""

import asyncio
import time
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace

import pytest
from prompt_toolkit.history import InMemoryHistory
from rich.console import RenderableType
from rich.segment import Segment
from rich.text import Text
from textual import events
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static

from vante.panel import SessionApp, format_tokens, run_app
from vante.progress import JobProgress
from vante.schema import VanteId
from vante.session import CompletionSnapshot, VanteCompleter
from vante.transcript import BusyIndicator, Reply, reply_markdown


def panel(
    progress: JobProgress | None = None,
    snapshot: CompletionSnapshot | None = None,
    *,
    status: Callable[[], str] = lambda: "",
    completer: VanteCompleter | None = None,
) -> SessionApp:
    return SessionApp(
        history=InMemoryHistory(),
        completer=completer or VanteCompleter(snapshot),
        model="sonnet",
        investigation="acme",
        policy=lambda: "off",
        status=status,
        progress=progress or JobProgress(),
    )


async def test_transcript_reflows_and_follows_only_at_bottom() -> None:
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot:
        view = app.transcript
        view.header(Text("Header"))
        reply = Reply(view)
        reply.feed("**word** " * 120)
        reply.flush()
        await pilot.pause()
        assert len(view.children) == 2
        height = view.children[1].size.height
        await pilot.resize_terminal(30, 16)
        await pilot.pause()
        assert view.children[1].size.height > height
        assert view.scroll_y == view.max_scroll_y > 0
        await pilot.press("pageup")
        position = view.scroll_y
        assert position < view.max_scroll_y
        view.notice(Text("more"))
        await pilot.pause()
        assert view.scroll_y == position
        await pilot.press("pagedown", "pagedown")
        view.notice(Text("last"))
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y


@pytest.mark.parametrize("reply", [True, False])
async def test_turn_timing_sits_one_blank_row_below_the_turn(reply: bool) -> None:
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.analyst_message(Text("question"))
        if reply:
            view.reply_block(reply_markdown("Done"), first=True)
        view.turn_timing(Text("  Worked for 3s · 12:00"))
        await pilot.pause()
        above, timing = view.children[-2], view.children[-1]
        assert timing.region.y == above.region.bottom + 1
        assert timing.region.height == 1


async def test_new_entries_below_a_held_view_are_counted_until_the_analyst_returns() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        view.notice(Text("line\n" * 30))
        await pilot.pause()
        assert not app.query_one("#unseen").display
        await pilot.press("pageup")
        position = view.scroll_y
        view.notice(Text("one"))
        view.reply_block(reply_markdown("two"), first=True)
        await pilot.pause()
        assert view.scroll_y == position
        assert rows(app, "unseen") == "↓ 2 new"
        await pilot.press("pagedown", "pagedown", "pagedown")
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        assert not app.query_one("#unseen").display
        view.notice(Text("three"))
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        assert not app.query_one("#unseen").display


async def test_sending_a_message_jumps_to_the_newest_entry() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot, asyncio.timeout(3):
        view = app.transcript
        view.notice(Text("line\n" * 30))
        reading = asyncio.create_task(app.read())
        await pilot.press("pageup", "pageup")
        view.notice(Text("unread"))
        await pilot.pause()
        assert rows(app, "unseen") == "↓ 1 new"
        await pilot.press("enter")
        assert await reading == ""
        await pilot.pause()
        assert view.scroll_y < view.max_scroll_y
        reading = asyncio.create_task(app.read())
        await pilot.press("h", "i", "enter")
        assert await reading == "hi"
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        assert not app.query_one("#unseen").display


async def test_scrolling_up_while_everything_fits_keeps_following() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        view.notice(Text("short"))
        await pilot.press("pageup")
        view.notice(Text("line\n" * 30))
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y > 0
        assert not app.query_one("#unseen").display


def mounted(app: SessionApp) -> list[str]:
    return [str(entry.content) for entry in app.transcript.query(Static)]


async def test_only_the_most_recent_entries_stay_mounted() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        for number in range(501):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        entries = mounted(app)
        assert entries[:2] == ["earlier messages trimmed", "entry 1"]
        assert entries[-1] == "entry 500"
        assert len(entries) == 501
        view.notice(Text("entry 501"))
        await pilot.pause()
        assert mounted(app)[:2] == ["earlier messages trimmed", "entry 2"]
        assert view.scroll_y == view.max_scroll_y


async def test_entries_above_a_held_view_are_trimmed_once_the_analyst_returns() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        for number in range(500):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        await pilot.press("pageup")
        position = view.scroll_y
        for number in range(500, 510):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        assert view.scroll_y == position
        assert mounted(app)[0] == "entry 0"
        assert rows(app, "unseen") == "↓ 10 new"
        view.follow()
        await pilot.pause()
        assert mounted(app)[:2] == ["earlier messages trimmed", "entry 10"]
        assert view.scroll_y == view.max_scroll_y


async def test_history_and_keys() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(3):
        reading = asyncio.create_task(app.read())
        await pilot.press("h", "i", "enter")
        assert await reading == "hi"
        reading = asyncio.create_task(app.read())
        await pilot.press("up", "home", "a", "end", "b", "enter")
        assert await reading == "ahib"


def rows(app: SessionApp, name: str) -> str:
    widget = app.query_one("#" + name, Static)
    strips = widget.render_lines(widget.region.reset_offset)
    return "\n".join(strip.text.rstrip() for strip in strips)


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
        assert "+2 more" in rows(app, "jobs")
        assert "l4" not in rows(app, "jobs")
        assert "5 queued" in rows(app, "footer")
        await pilot.press("ctrl+j")
        assert "l5" in rows(app, "jobs")
        await pilot.press("ctrl+j", "ctrl+q", "enter")
        assert await reading == "d"


@pytest.mark.parametrize(
    ("prefix", "key", "entry", "summary"),
    [
        ("/", "a", "/approve", "Approve one or more leads"),
        ("/auto ", "p", "passive", "passive leads"),
        ("@e", "1", "e1", "example.org"),
    ],
)
async def test_completion_overlays_transcript_above_fixed_input(
    prefix: str, key: str, entry: str, summary: str
) -> None:
    app = panel(snapshot=CompletionSnapshot(entity_ids=(("e1", "example.org"),)))
    async with app.run_test() as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.pause()
        editor = app.query_one("#editor")
        footer = app.query_one("#footer")
        menu = app.query_one("#completions")
        editor_region = editor.region
        footer_region = footer.region
        footer_text = rows(app, "footer")
        transcript_region = app.transcript.region

        def assert_fixed() -> None:
            assert editor.region == editor_region
            assert footer.region == footer_region
            assert rows(app, "footer") == footer_text
            assert app.transcript.region == transcript_region

        for keys in (prefix, key):
            await pilot.press(*keys)
            assert_fixed()
            assert menu.region.bottom == editor.region.y
            assert app.get_widget_at(2, menu.region.y)[0] is menu
            assert any(
                line.lstrip("› ").startswith(entry) and summary in line
                for line in rows(app, "completions").splitlines()
            )
        await pilot.press("x")
        assert not menu.display
        assert_fixed()
        await pilot.press("enter")
        assert await reading == prefix + key + "x"


def highlighted(app: SessionApp) -> str | None:
    """The completion the marker points at."""
    lines = [line for line in rows(app, "completions").splitlines() if line.startswith("› ")]
    assert len(lines) <= 1
    return lines[0].split()[1] if lines else None


async def test_arrows_move_the_highlight_through_the_completions() -> None:
    app = panel()
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press("h", "i", "enter")
        assert await reading == "hi"
        reading = asyncio.create_task(app.read())
        await pilot.press("/")
        assert highlighted(app) == "/leads"
        await pilot.press("down")
        assert highlighted(app) == "/approve"
        assert rows(app, "editor").strip() == "❯ /"
        await pilot.press("up", "up")
        assert highlighted(app) == "/quit"
        assert len(rows(app, "completions").splitlines()) == 8
        await pilot.press("down")
        assert highlighted(app) == "/leads"
        reading.cancel()


@pytest.mark.parametrize(
    ("keys", "message"),
    [
        # The highlighted command runs, whether or not it could take an argument.
        (["/", "enter"], "/leads"),
        (["/", "up", "enter"], "/quit"),
        ([*"/CLA", "enter"], "/claims"),
        # A command that needs an argument waits for one, then the next Enter runs it.
        ([*"/ap", "enter", "down", "down", "enter", "enter"], "/approve l3"),
        ([*"/ap", "enter", "enter"], "/approve "),
        # Typed in full, there is nothing left to accept.
        ([*"/cancel l3", "enter"], "/cancel l3"),
        ([*"/cancel l1", "enter"], "/cancel l1"),
        ([*"/leads OPEN", "enter"], "/leads open"),
        # Untouched argument completions don't add an argument.
        ([*"/claims ", "enter"], "/claims "),
        # Accepting in the middle of a line keeps the rest.
        ([*"/ap l3", *["left"] * 3, "enter"], "/approve l3"),
    ],
)
async def test_enter_runs_the_highlighted_command(keys: list[str], message: str) -> None:
    app = panel(
        snapshot=CompletionSnapshot(
            lead_ids=(("l12", "proposed"), ("l3", "running")),
            active_lead_ids=("l12", "l1", "l3"),
        )
    )
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*keys)
        assert await reading == message


@pytest.mark.parametrize(
    ("keys", "draft"),
    [
        (["/", "tab"], "/leads "),
        (["/", "up", "tab"], "/quit"),
        ([*"/ap", "tab"], "/approve "),
        # Tab takes the first completion when none is highlighted.
        ([*"/ap", "tab", "tab"], "/approve l12"),
        ([*"/ap l3", *["left"] * 3, "tab"], "/approve l3"),
    ],
)
async def test_tab_writes_the_highlighted_completion_into_the_input(
    keys: list[str], draft: str
) -> None:
    app = panel(
        snapshot=CompletionSnapshot(lead_ids=(("l12", "proposed"), ("l3", "running"))),
    )
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*keys)
        assert not reading.done()
        assert rows(app, "editor").strip() == "❯ " + draft.rstrip()
        await pilot.press("escape", "enter")
        assert await reading == draft


async def test_esc_and_accepting_an_id_close_the_completions_until_the_draft_changes() -> None:
    app = panel(snapshot=CompletionSnapshot(lead_ids=(("l1", "proposed"), ("l12", "proposed"))))
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        menu = app.query_one("#completions")
        await pilot.press("/")
        assert menu.display
        await pilot.press("escape")
        assert not menu.display
        assert rows(app, "editor").strip() == "❯ /"
        await pilot.press("a")
        assert highlighted(app) == "/approve"
        await pilot.press("enter", "l", "tab")
        assert rows(app, "editor").strip() == "❯ /approve l1"
        assert not menu.display
        await pilot.press("2")
        assert highlighted(app) == "l12"
        await pilot.press("escape", "enter")
        assert await reading == "/approve l12"


async def test_arrows_browse_history_past_a_recalled_command() -> None:
    app = panel()
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        for message in ("one", "/claims", "two"):
            reading = asyncio.create_task(app.read())
            await pilot.press(*message, "enter")
            assert await reading == message
        reading = asyncio.create_task(app.read())
        for key, recalled in (
            ("up", "two"),
            ("up", "/claims"),
            ("up", "one"),
            ("down", "/claims"),
            ("down", "two"),
            ("up", "/claims"),
        ):
            await pilot.press(key)
            assert rows(app, "editor").strip() == "❯ " + recalled
            assert not app.query_one("#completions").display
        await pilot.press("enter")
        assert await reading == "/claims"


@pytest.mark.parametrize("draft", ["/reject c1", "/cancel l1", "why @e1"])
async def test_enter_never_swaps_a_typed_id_for_a_longer_one(draft: str) -> None:
    app = panel(
        snapshot=CompletionSnapshot(
            entity_ids=(("e12", "example.org"),),
            claim_ids=(("c1", "confirmed"), ("c12", "proposed")),
            active_lead_ids=("l12",),
        )
    )
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*draft)
        assert app.query_one("#completions").display
        assert highlighted(app) is None
        await pilot.press("enter")
        assert await reading == draft


async def test_moving_the_cursor_does_not_reopen_closed_completions() -> None:
    app = panel()
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press("/", "l", "escape", "left", "right")
        assert not app.query_one("#completions").display
        reading.cancel()


async def test_chat_text_after_a_leading_space_opens_no_commands() -> None:
    app = panel()
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press("space", "h", "i", "home")
        assert not app.query_one("#completions").display
        reading.cancel()


async def test_confirm_waits_for_a_proposed_claim() -> None:
    app = panel(
        snapshot=CompletionSnapshot(claim_ids=(("c1", "confirmed"), ("c2", "proposed"))),
    )
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*"/conf", "enter")
        assert rows(app, "completions").split() == ["c2", "proposed"]
        await pilot.press("down", "enter", "enter")
        assert await reading == "/confirm c2"


async def test_highlight_stays_on_its_lead_when_the_completions_change() -> None:
    completer = VanteCompleter(
        CompletionSnapshot(lead_ids=(("l1", "running"), ("l2", "proposed"), ("l3", "proposed")))
    )
    app = panel(completer=completer)
    async with app.run_test(size=(80, 24)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*"/approve l", "down")
        assert highlighted(app) == "l2"
        completer.snapshot = CompletionSnapshot(lead_ids=(("l2", "proposed"), ("l3", "proposed")))
        app.redraw()
        await pilot.pause()
        assert highlighted(app) == "l2"
        await pilot.press("enter", "enter")
        assert await reading == "/approve l2"


@pytest.mark.parametrize("height", [12, 6])
async def test_completions_fit_above_a_wrapped_draft(height: int) -> None:
    entities = tuple((f"e{n}", f"host{n}.example.org") for n in range(1, 10))
    app = panel(snapshot=CompletionSnapshot(entity_ids=entities))
    async with app.run_test(size=(20, height)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*"word " * 8, "@", "e")
        await pilot.pause()
        editor = app.query_one("#editor")
        menu = app.query_one("#completions")
        assert editor.region.height > (1 if height < 8 else 3)
        assert menu.display
        assert menu.region.y >= 0
        assert menu.region.bottom == editor.region.y
        assert rows(app, "completions").splitlines()[0].startswith("› e1")
        await pilot.press("escape", "ctrl+u", "enter")
        reading.cancel()


@pytest.mark.parametrize(
    ("draft", "keys", "message"),
    [
        ("ask about @e1", ["down", "tab"], "ask about e12"),
        ("ask about @e1", ["down", "enter"], "ask about e12"),
        ("why did $l", ["tab"], "why did l3"),
        ("ask about @e1", ["tab", "tab"], "ask about e1"),
    ],
)
async def test_accepting_a_sigil_completion_leaves_the_bare_id(
    draft: str, keys: list[str], message: str
) -> None:
    app = panel(
        snapshot=CompletionSnapshot(
            entity_ids=(("e1", "example.org"), ("e12", "www.example.org")),
            lead_ids=(("l3", "proposed · infra-mapper"),),
        )
    )
    async with app.run_test() as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*draft)
        assert rows(app, "completions")
        await pilot.press(*keys)
        assert rows(app, "editor").strip() == "❯ " + message
        await pilot.press("enter")
        assert await reading == message


async def test_plain_words_open_no_id_completion() -> None:
    app = panel(snapshot=CompletionSnapshot(entity_ids=(("e1", "example.org"),)))
    async with app.run_test() as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press(*"tell me about e")
        assert not app.query_one("#completions").display
        await pilot.press("tab", "enter")
        assert await reading == "tell me about e"


async def test_draft_completion_and_consent() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press("/", "a", "p")
        assert rows(app, "completions").startswith("› /approve")
        app.pause()
        assert await reading is None
        await pilot.press("y", "enter")
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        await pilot.pause()
        assert "Pull?" in rows(app, "editor")
        await pilot.press("ctrl+c")
        assert not await asking
        reading = asyncio.create_task(app.read())
        await pilot.press("tab", "enter")
        assert await reading == "/approve "


@pytest.mark.parametrize(
    ("keys", "default", "answer"),
    [
        (["enter"], True, True),
        (["enter"], False, False),
        (["n", "enter"], True, False),
        (["y", "enter"], False, True),
    ],
)
async def test_answers(keys: list[str], default: bool, answer: bool) -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(3):
        asking = asyncio.create_task(app.ask("Go on? ", default=default))
        await pilot.pause()
        await pilot.press(*keys)
        assert await asking is answer


async def test_a_question_is_answered_outside_textuals_test_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `run_test` sets the app's own task, which `run_async` never does (Textual 8.2.8).
    app = panel()
    monkeypatch.setattr(app, "run_async", partial(app.run_async, headless=True, size=(80, 24)))
    answers: list[bool] = []

    async def start() -> None:
        asking = asyncio.create_task(app.ask("Go on? ", default=False))
        app.post_message(events.Key("y", "y"))
        app.post_message(events.Key("enter", "\r"))
        answers.append(await asking)

    async with asyncio.timeout(5):
        await run_app(app, start)
    assert answers == [True]


async def test_an_answer_counts_only_once_the_question_is_painted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = panel()
    monkeypatch.setattr(app, "run_async", partial(app.run_async, headless=True, size=(80, 24)))
    log: list[str] = []

    def accept_from_now() -> float:
        log.append("accepts answers")
        return time.monotonic()

    async def start() -> None:
        display = app._display

        def record(screen: Screen[object], renderable: RenderableType | None) -> None:
            if renderable is not None and "Pull?" in str(app.query_one("#editor", Static).content):
                log.append("painted")
            display(screen, renderable)

        monkeypatch.setattr(app, "_display", record)
        monkeypatch.setattr("vante.panel.time", SimpleNamespace(monotonic=accept_from_now))
        # Work already waiting on the screen must not make it report a refresh early.
        app.screen.call_later(lambda: None)
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        while "accepts answers" not in log:
            await asyncio.sleep(0)
        app.post_message(events.Key("enter", "\r"))
        assert await asking

    async with asyncio.timeout(5):
        await run_app(app, start)
    assert log[0] == "painted"


async def test_turn_progress_precedes_the_streamed_reply() -> None:
    activity = ""
    app = panel(status=lambda: activity)
    async with app.run_test() as pilot:
        view = app.transcript
        view.analyst_message(Text("hello"))
        activity = "✻ Thinking… 1s"
        app.thinking("lead", "temporary")
        view.reply_block(reply_markdown("answer"), first=True)
        await pilot.pause()
        assert len(view.children) == 3
        assert view.children[1].render_line(0).text.strip() == "✻ Thinking… 1s"
        assert view.children[1].render_line(1).text.strip() == "temporary"
        assert view.following
        activity = ""
        app.thinking("lead", None)
        await pilot.pause()
        assert len(view.children) == 2


async def test_specialist_thinking_between_turns_stays_below_new_entries() -> None:
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("first"))
        app.thinking("l1", "checking hosts")
        await pilot.pause()
        view.notice(Text("⎿ Lead l2 done"))
        await pilot.pause()
        assert isinstance(view.children[-1], BusyIndicator)
        newest = view.children[-2]
        assert isinstance(newest, Static)
        assert str(newest.content) == "⎿ Lead l2 done"
        app.thinking("l1", None)
        await pilot.pause()
        assert not view.query(BusyIndicator)


async def test_narrow_terminal_and_thinking() -> None:
    app = panel()
    async with app.run_test(size=(20, 28)) as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        app.thinking("l1", "job one")
        app.thinking("lead", "old\nfirst\nsecond\nthird")
        await pilot.pause()
        assert str(app.transcript.query_one(BusyIndicator).content) == "first\nsecond\nthird"
        app.thinking("lead", None)
        await pilot.press("?")
        assert "ctrl+d" in rows(app, "footer")
        assert str(app.transcript.query_one(BusyIndicator).content) == "l1 · job one"
        app.thinking("l1", None)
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


def backgrounds(widget: Widget) -> set[str]:
    """Collect the background colours of every cell, gutter included."""
    colours: set[str] = set()
    for strip in widget.render_lines(widget.region.reset_offset):
        assert strip.cell_length == widget.region.width
        colours.update(background(segment) for segment in strip)
    return colours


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


CURSOR = "#acb1aa"


def background(segment: Segment) -> str:
    assert segment.style is not None
    assert segment.style.bgcolor is not None
    return segment.style.bgcolor.name


def colours(widget: Widget, y: int) -> list[tuple[str, str]]:
    """Each run of text on row `y` of `widget` with its foreground colour, blanks left out."""
    runs: list[tuple[str, str]] = []
    for segment in widget.render_lines(widget.region.reset_offset)[y]:
        if segment.text.strip():
            assert segment.style is not None
            assert segment.style.color is not None
            runs.append((segment.text.strip(), segment.style.color.name))
    return runs


async def test_transcript_entries_use_the_gray_palette() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        view = app.transcript
        view.analyst_message(Text("hello"))
        view.reply_block(reply_markdown("Found `e1` here"), first=True)
        view.notice(Text("Proposed c7 for review"))
        view.notice(Text("careful", style="yellow"))
        view.turn_timing(Text("  Worked for 3s · 12:00"))
        await pilot.pause()
        message, reply, notice, warning, timing = view.entries
        assert message.region.height == 3
        assert backgrounds(message) == {"#363636"}
        assert colours(message, 1) == [("›", "#969696"), ("hello", "#ffffff")]
        assert colours(reply, 0) == [
            ("•", "#888888"),
            ("Found", "#ffffff"),
            ("e1", "#ffffff"),
            ("here", "#ffffff"),
        ]
        assert colours(notice, 0) == [("Proposed c7 for review", "#888888")]
        assert colours(warning, 0) == [("careful", "#ffff00")]
        assert colours(timing, 0) == [("Worked for 3s · 12:00", "#888888")]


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
        for _ in range(len(draft) + 1):
            editor = app.query_one("#editor")
            under_cursor += "".join(
                segment.text
                for strip in editor.render_lines(editor.region.reset_offset)
                for segment in strip
                if background(segment) == CURSOR
            )
            app.post_message(events.Key("left", None))
            await asyncio.sleep(0.02)
        assert under_cursor == (draft + " ")[::-1]
        await pilot.press("enter")
        assert await reading == draft


async def test_a_phrase_wrapped_in_a_message_is_found() -> None:
    app = panel()
    async with app.run_test(size=(20, 14)) as pilot, asyncio.timeout(5):
        app.transcript.analyst_message(Text("x" * 14 + " Jane " + "y" * 30))
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f")
        app.post_message(events.Paste("jane " + "y" * 30))
        await pilot.pause()
        assert "match 1 of 1" in rows(app, "footer")
        await pilot.press("escape")
        app.pause()
        assert await reading is None


async def test_a_blank_row_separates_the_transcript_from_the_input() -> None:
    app = panel()
    async with app.run_test(size=(40, 20)) as pilot, asyncio.timeout(5):
        view = app.transcript
        reading = asyncio.create_task(app.read())
        view.notice(Text("line\n" * 40 + "last"))
        await pilot.pause()
        editor = app.query_one("#editor")
        assert view.entries[-1].region.bottom == editor.region.y - 1
        await pilot.press("pageup")
        assert view.region.bottom == editor.region.y - 1
        await pilot.resize_terminal(40, 6)
        await pilot.pause()
        assert view.region.bottom == editor.region.y - 1
        app.pause()
        assert await reading is None


async def test_a_command_result_sits_one_blank_row_below_the_command() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        view = app.transcript
        view.analyst_message(Text("/claims"))
        view.command_output(Text("c7  proposed"))
        await pilot.pause()
        command, result = view.entries
        assert result.region.y == command.region.bottom + 1


async def test_short_terminal_drops_padding() -> None:
    app = panel()
    async with app.run_test(size=(40, 7)) as pilot, asyncio.timeout(3):
        reading = asyncio.create_task(app.read())
        await pilot.pause()
        assert rows(app, "editor") == "❯ Ask about this investigation, or type…"
        app.pause()
        assert await reading is None


async def test_short_transcript_starts_at_the_top_of_the_screen() -> None:
    app = panel()
    async with app.run_test(size=(50, 20)) as pilot:
        view = app.transcript
        view.header(Text("banner\nmodel"))
        await pilot.pause()
        assert view.children[0].region.y == 0
        view.notice(Text("first message"))
        await pilot.pause()
        header, message = view.children
        assert header.region.y == 0
        assert message.region.y == 2


async def test_mouse_wheel_stops_at_header() -> None:
    app = panel()
    async with app.run_test(size=(50, 10)) as pilot:
        view = app.transcript
        view.header(Text("header"))
        view.notice(Text("line\n" * 12))
        await pilot.pause()
        assert view.scroll_y > 0
        for _ in range(4):
            view.post_message(events.MouseScrollUp(view, 1, 1, 0, -1, 0, False, False, False))
        await pilot.pause()
        assert view.scroll_y == 0
        assert view.children[0].region.y == 0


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


async def test_expanded_jobs_and_disclosures_are_visible() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with app.run_test() as pilot, asyncio.timeout(4):
        reading = asyncio.create_task(app.read())
        for n in range(1, 11):
            progress.queue(VanteId.parse(f"l{n}"))
        app.transcript.header(Text("header\n" * 50))
        await pilot.press("ctrl+j")
        assert "l10" in rows(app, "jobs")
        await pilot.press("pageup")
        app.pause()
        assert await reading is None
        app.transcript.notice(Text("Provider details"))
        await pilot.pause()
        assert rows(app, "unseen") == "↓ 1 new"
        question = asyncio.create_task(app.ask("Approve?", default=False, drop_typeahead=True))
        await pilot.pause()
        assert app.transcript.scroll_y == app.transcript.max_scroll_y
        assert not app.query_one("#unseen").display
        await pilot.press("n", "enter")
        assert not await question


async def test_claim_notice_uses_current_width() -> None:
    from vante.transcript import ClaimNotice

    app = panel()
    async with app.run_test(size=(18, 12)) as pilot:
        app.transcript.notice(ClaimNotice("c1", "organization: Example"))
        await pilot.pause()
        entry = app.transcript.query_one(Static)
        assert entry.size.height == 1
        assert entry.render_line(0).text.startswith("c1:")
        await pilot.resize_terminal(80, 12)
        await pilot.pause()
        assert "Proposed c1 for review: organization: Example" in entry.render_line(0).text


def watch_input(app: SessionApp, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Record whether the input is mounted, displayed and non-empty, now and in each painted frame.

    Sampling on paint rather than polling keeps the watcher off the CPU between frames: Pilot
    waits for the process to go idle after each key, and a busy poller makes those waits run
    towards their one-second cap.
    """
    editor = app.query_one("#editor", Static)
    seen: list[bool] = []

    def sample() -> None:
        content = editor.content
        shown = isinstance(content, Text) and bool(content.plain.strip())
        seen.append(editor.is_mounted and editor.display and shown)

    display = app._display

    def record(screen: Screen[object], renderable: RenderableType | None) -> None:
        if renderable is not None:
            sample()
        display(screen, renderable)

    # The frame already on screen isn't painted again until something changes.
    sample()
    monkeypatch.setattr(app, "_display", record)
    return seen


async def test_input_stays_on_screen_across_submits_and_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        # A question before the first read, such as an image pull at startup.
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        await pilot.pause()
        with monkeypatch.context() as patch:
            seen = watch_input(app, patch)
            await submit_and_answer(app, pilot, asking)
        assert seen
        assert all(seen), seen.index(False)


async def submit_and_answer(
    app: SessionApp, pilot: Pilot[None], startup_question: asyncio.Task[bool]
) -> None:
    await pilot.press("enter")
    assert await startup_question
    await pilot.pause()
    for line in ("hello", "/status"):
        reading = asyncio.create_task(app.read())
        await pilot.press(*line, "enter")
        assert await reading == line
        await pilot.pause()
    reading = asyncio.create_task(app.read())
    await pilot.press("d", "r")
    app.pause()
    assert await reading is None
    asking = asyncio.create_task(app.ask("Quit? [y/N] ", default=False))
    await pilot.pause()
    assert "Quit?" in rows(app, "editor")
    await pilot.press("enter")
    assert not await asking
    await pilot.pause()
    assert "❯ dr" in rows(app, "editor")


def in_view(app: SessionApp, entry: Widget) -> bool:
    view = app.transcript
    top = view.scroll_y
    return top <= entry.virtual_region.y < top + view.scrollable_content_region.height


async def test_ctrl_f_steps_through_matches_and_esc_restores_the_draft() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("Alpha host"))
        view.notice(Text("line\n" * 30))
        view.notice(Text("alpha again"))
        view.notice(Text("line\n" * 30))
        await pilot.pause()
        first, second = view.children[0], view.children[2]
        reading = asyncio.create_task(app.read())
        await pilot.press("d", "r", "ctrl+f", *"ALPHA")
        assert "find: ALPHA" in rows(app, "editor")
        assert "match 2 of 2" in rows(app, "footer")
        assert in_view(app, second)
        await pilot.press("up")
        assert "match 1 of 2" in rows(app, "footer")
        assert in_view(app, first)
        await pilot.press("enter")
        assert "match 2 of 2" in rows(app, "footer")
        assert in_view(app, second)
        await pilot.press("down")
        assert "match 1 of 2" in rows(app, "footer")
        await pilot.press("escape")
        assert "❯ dr" in rows(app, "editor")
        assert "match" not in rows(app, "footer")
        await pilot.press("enter")
        assert await reading == "dr"


def marked(entry: Widget, attribute: str) -> list[str]:
    """The text of every rendered cell run in `entry` drawn with `attribute`, such as reverse."""
    runs: list[str] = []
    for y in range(entry.size.height):
        for segment in entry.render_line(y):
            if segment.style is not None and getattr(segment.style, attribute):
                runs.append(segment.text)
    return runs


@pytest.mark.parametrize("no_color", ["", "1"])
async def test_current_match_is_reverse_video_and_reflows(
    monkeypatch: pytest.MonkeyPatch, no_color: str
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        reply = Reply(view)
        reply.feed("filler " * 60 + "Needle here, and another needle.\n\n")
        reply.flush()
        await pilot.pause()
        entry = view.entries[0]
        original = entry.content
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"needle")
        await pilot.pause()
        assert "match 2 of 2" in rows(app, "footer")
        assert marked(entry, "reverse") == ["needle"]
        assert marked(entry, "underline") == ["Needle"]
        height = entry.size.height
        await pilot.resize_terminal(30, 16)
        await pilot.pause()
        assert entry.size.height > height
        assert marked(entry, "reverse") == ["needle"]
        assert "match 2 of 2" in rows(app, "footer")
        await pilot.press("escape")
        await pilot.pause()
        assert entry.content is original
        assert not marked(entry, "reverse")
        app.pause()
        assert await reading is None


@pytest.mark.parametrize("reply", [False, True])
async def test_search_finds_a_long_id_across_folds_on_resize(reply: bool) -> None:
    app = panel()
    identifier = "0123456789abcdef0123456789abcdef"
    async with app.run_test(size=(16, 16)) as pilot:
        view = app.transcript
        if reply:
            view.reply_block(reply_markdown(identifier), first=True)
        else:
            view.notice(Text(identifier))
        await pilot.pause()
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f")
        app.post_message(events.Paste(identifier))
        await pilot.pause()
        for width in (16, 22, 60):
            await pilot.resize_terminal(width, 16)
            await pilot.pause()
            assert "match 1 of 1" in rows(app, "footer")
            assert "".join(marked(view.entries[0], "reverse")).replace(" ", "") == identifier
        app.pause()
        assert await reading is None


async def test_a_phrase_matches_across_a_line_wrap() -> None:
    app = panel()
    async with app.run_test(size=(20, 12)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("x" * 14 + " Jane Doe"))
        await pilot.pause()
        entry = view.entries[0]
        assert entry.size.height == 2
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"jane doe")
        await pilot.pause()
        assert "match 1 of 1" in rows(app, "footer")
        assert "".join(marked(entry, "reverse")).split() == ["Jane", "Doe"]
        app.pause()
        assert await reading is None


async def test_the_busy_indicator_is_never_searched() -> None:
    app = panel(status=lambda: "needle check · 3s")
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("one needle"))
        app.thinking("lead", "a needle in the reasoning")
        await pilot.pause()
        busy = app.query_one(BusyIndicator)
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"needle")
        await pilot.pause()
        assert "match 1 of 1" in rows(app, "footer")
        assert not marked(busy, "reverse")
        assert not marked(busy, "underline")
        app.pause()
        assert await reading is None


async def test_trimmed_entries_are_reported_as_not_searchable() -> None:
    app = panel()
    async with app.run_test(size=(80, 12)) as pilot, asyncio.timeout(10):
        view = app.transcript
        view.notice(Text("entry kept"))
        await pilot.pause()
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"entry 0")
        assert "no matches" in rows(app, "footer")
        assert "trimmed" not in rows(app, "footer")
        await pilot.press("escape", "enter")
        assert await reading == ""
        for number in range(501):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"entry 0")
        await pilot.resize_terminal(40, 12)
        await pilot.pause()
        footer = rows(app, "footer")
        assert "no matches" in footer
        assert "trimmed" in footer
        assert "not searched" in footer
        app.pause()
        assert await reading is None


async def test_entries_that_arrive_during_a_search_are_found_on_the_next_step() -> None:
    app = panel()
    async with app.run_test(size=(80, 12)) as pilot, asyncio.timeout(5):
        view = app.transcript
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"late")
        assert "no matches" in rows(app, "footer")
        view.notice(Text("a late entry"))
        await pilot.pause()
        await pilot.press("down")
        assert "match 1 of 1" in rows(app, "footer")
        app.pause()
        assert await reading is None
