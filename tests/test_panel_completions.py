"""The completions above the input: which open, which is highlighted and what accepting does."""

import asyncio

import pytest
from panel_support import panel, rows

from vante.panel import SessionApp
from vante.session._command_definition import CompletionSnapshot
from vante.session._commands import VanteCompleter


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
        ([*"/fi", "enter"], "/find"),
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
