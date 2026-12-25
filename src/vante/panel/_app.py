"""The Textual app: the transcript above the bottom panel, and the keys that reach them."""

import asyncio
import os
import time
from typing import Protocol, override

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer
from prompt_toolkit.document import Document
from prompt_toolkit.history import History
from rich.cells import chop_cells
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.containers import Container
from textual.filter import NoColor
from textual.screen import Screen
from textual.widgets import Static

from vante.agent_tabs import SPINNER_INTERVAL, AgentView, tab_strip
from vante.completions import CompletionMenu
from vante.panel._editing import edit, paste
from vante.panel._footer import FOOTER_ROWS, Footer, OpenInvestigation
from vante.panel._input_line import InputRenderer
from vante.panel._tab_selection import TabSelection
from vante.progress import JobProgress
from vante.transcript import TranscriptSearch, TranscriptView


class LeadAgentActivity(Protocol):
    """What the lead agent is doing, as the panel shows and interrupts it."""

    def status(self) -> str:
        """The busy indicator's line, or nothing while no turn is under way."""
        ...

    def queued(self) -> str:
        """The line about messages waiting for their turn, or nothing without any."""
        ...

    def interrupt(self) -> bool:
        """Discard the chat turn under way. Returns `False` when there is none to discard."""
        ...


class SessionScreen(Screen[None], inherit_bindings=False):
    """Leave Ctrl-C to the editor even when transcript text is selected."""


class SessionApp(App[None], inherit_bindings=False):
    """Keep the editor alive across questions and the transcript across turns."""

    CSS = """
    Screen { background: ansi_default; color: ansi_default; }
    #stage { height: 1fr; margin-bottom: 1; layers: transcript agent; }
    TranscriptView, AgentView { height: 1fr; scrollbar-size: 1 1; }
    AgentView { layer: agent; background: ansi_default; }
    .analyst { background: #363636; color: #ffffff; padding: 1 0; }
    .reply { color: #ffffff; }
    .notice { color: #888888; }
    #editor {
        text-wrap: nowrap; text-overflow: fold;
        background: #2c2c2c; color: #ffffff;
        max-height: 50%; overflow-y: auto;
        padding: 1 0;
    }
    #editor.no-color {
        padding: 0;
        border-top: solid ansi_default; border-bottom: solid ansi_default;
    }
    #editor.compact { padding: 0; border: none; }
    #footer, #agents, #queued, #unseen { text-wrap: nowrap; text-overflow: clip; }
    #footer { padding-left: 2; }
    #completions {
        overlay: screen; offset: 0 -100%;
        background: ansi_default; text-wrap: nowrap; text-overflow: clip;
    }
    #footer.shortcuts { text-wrap: wrap; text-overflow: fold; }
    #editor.question { text-wrap: wrap; }
    """
    AUTO_FOCUS = None

    @override
    def get_default_screen(self) -> SessionScreen:
        return SessionScreen()

    def __init__(
        self,
        *,
        history: History,
        completer: Completer,
        investigation: OpenInvestigation,
        activity: LeadAgentActivity,
        progress: JobProgress,
    ) -> None:
        super().__init__(ansi_color=True)
        # Textual treats even an empty NO_COLOR as set.
        if self.no_color and os.getenv("NO_COLOR") == "":
            self.no_color = False
            for line_filter in self.get_line_filters():
                if isinstance(line_filter, NoColor):
                    line_filter.enabled = False
        self._activity = activity
        self._progress = progress
        self._footer = Footer(investigation, progress)
        self._tabs = TabSelection(progress)
        self._thoughts: dict[str, str] = {}
        self._question = ""
        self._reading = False
        self._editor = Buffer(history=history, completer=completer, multiline=False)
        self._menu = CompletionMenu(self._editor)
        self._answer = Buffer(multiline=False)
        self._query = Buffer(multiline=False)
        self._search: TranscriptSearch | None = None
        self.transcript = TranscriptView()
        self._agent_view = AgentView()
        self._keys: asyncio.Queue[events.Key | events.Paste | None] = asyncio.Queue()
        self._slots = {
            name: Static(id=name)
            for name in (
                "unseen",
                "queued",
                "agents",
                "completions",
                "editor",
                "footer",
            )
        }
        # Once shown, the input stays on screen across submits and questions.
        self._input_shown = False

    @override
    def compose(self) -> ComposeResult:
        yield Container(self.transcript, self._agent_view, id="stage")
        yield from self._slots.values()

    def on_mount(self) -> None:
        self._unsubscribe = self._progress.subscribe(self.redraw)
        self.set_interval(0.5, self.redraw)
        self.set_interval(SPINNER_INTERVAL, self._spin)
        self.redraw()

    def on_unmount(self) -> None:
        self._unsubscribe()

    def on_resize(self) -> None:
        if self._search is not None:
            # Entries rewrap on the next layout, so count matches after it.
            self.call_after_refresh(self._relayout_search)
        # Textual stores the new size only after this handler.
        self.call_later(self.redraw)

    def _relayout_search(self) -> None:
        if self._search is not None:
            self._search.relayout()
            self.redraw()

    def on_transcript_view_unseen(self) -> None:
        self.redraw()

    def on_key(self, event: events.Key) -> None:
        view = self.transcript if self._tabs.job is None else self._agent_view
        if event.key == "pageup":
            view.scroll_page_up(animate=False)
        elif event.key == "pagedown":
            if view.scroll_y < view.max_scroll_y:
                view.scroll_page_down(animate=False)
        else:
            self._keys.put_nowait(event)

    def on_paste(self, event: events.Paste) -> None:
        self._keys.put_nowait(event)

    def thinking(self, source: str, delta: str | None) -> None:
        """Keep a bounded, independent tail per active model call."""
        if delta is None:
            self._thoughts.pop(source, None)
        else:
            clean = "".join(c if c.isprintable() or c == "\n" else " " for c in delta)
            self._thoughts[source] = (self._thoughts.get(source, "") + clean)[-4096:]
        self.redraw()

    def _thinking_rows(self) -> str:
        """The end of the lead agent's reasoning. A specialist's shows in its agent view."""
        width = max(1, self.transcript.scrollable_content_region.width)
        lines = self._thoughts.get("lead", "").splitlines()[-3:]
        return "\n".join([row for line in lines for row in chop_cells(line, width)][-3:])

    def _draw_agents(self) -> None:
        jobs = self._tabs.refresh()
        opened = self._tabs.job
        strip = tab_strip(
            jobs if self._input_shown else [],
            None if opened is None else opened.lead_id,
            lead_agent_busy=bool(self._activity.status()),
            width=self.size.width,
        )
        self._show("agents", strip)
        thought = "" if opened is None else self._thoughts.get(str(opened.lead_id), "")
        self._agent_view.show(opened, thought)

    def _spin(self) -> None:
        if any(job.state == "running" for job in self._progress.jobs()):
            self._draw_agents()

    def redraw(self) -> None:
        if not self.transcript.is_mounted:
            return
        self._draw_agents()
        unseen = self.transcript.unseen
        # The count belongs to the transcript, which the agent view covers.
        show_unseen = unseen and self._tabs.job is None
        self._show("unseen", Text(f"↓ {unseen} new" if show_unseen else "", style="dim"))
        self.transcript.show_busy(self._activity.status(), self._thinking_rows())
        visible = self._input_shown
        queued = self._activity.queued() if visible else ""
        self._show("queued", Text(queued, style="dim", no_wrap=True))
        editor = self._slots["editor"]
        editor.set_class(bool(self._question), "question")
        editor.set_class(self.no_color, "no-color")
        editor.set_class(self._input_renderer.compact, "compact")
        line = self._input_line()
        self._show("editor", line if visible else Text())
        self._show("completions", self._completions(line) if visible else Text())
        self._slots["footer"].set_class(self._footer.showing_shortcuts, "shortcuts")
        self._show("footer", self._footer.draw(self._search) if visible else Text())

    def _show(self, name: str, text: Text) -> None:
        slot = self._slots[name]
        if slot.content != text:
            slot.display = bool(text)
            slot.update(text)

    @property
    def _input_renderer(self) -> InputRenderer:
        return InputRenderer(self.size.width, self.size.height, self.no_color)

    def _input_line(self) -> Text:
        renderer = self._input_renderer
        if self._search is not None:
            return renderer.draw_search_query(self._query)
        if self._question:
            return renderer.draw_question(self._question, self._answer)
        return renderer.draw_draft(self._editor)

    def _completions(self, input_line: Text) -> Text:
        """The completions, never more than fit between the top and a wrapped input."""
        if self._question or self._search is not None:
            return Text()
        input_rows = input_line.plain.count("\n") + 1
        padding = self._input_renderer.padding
        return self._menu.render(
            max(1, self.size.width), self.size.height - input_rows - padding - FOOTER_ROWS
        )

    @property
    def tokens(self) -> int:
        """LLM tokens used in this session across all roles."""
        return self._footer.tokens

    def add_tokens(self, count: int) -> None:
        """Add LLM tokens used in this session to the footer total."""
        self._footer.tokens += count
        self.redraw()

    def update_proposed(self, count: int) -> None:
        """Show the investigation's proposed lead count in the footer."""
        self._footer.proposed = count
        self.redraw()

    def pause(self) -> None:
        if self._reading:
            self._keys.put_nowait(None)

    async def read(self) -> str | None:
        self._input_shown = self._reading = True
        self._editor.load_history_if_not_yet_loaded()
        try:
            line = await self._read_input()
        finally:
            self._reading = self._footer.showing_shortcuts = False
        if line is not None and line.strip():
            self._tabs.close()
            self.transcript.follow()
            self.redraw()
        return line

    async def find(self, query: str) -> None:
        """Search the transcript for `query` until the analyst presses Esc."""
        self._input_shown = self._reading = True
        try:
            await self._find(query)
        finally:
            self._reading = False

    async def _find(self, query: str) -> bool:
        """Search until Esc or Ctrl-C. Returns `False` when a question paused the input."""
        search = self._search = TranscriptSearch(self.transcript)
        self._tabs.close()
        self._query.reset(Document(query))
        search.find(query)
        try:
            while True:
                self.redraw()
                event = await self._keys.get()
                if event is None:
                    return False
                if isinstance(event, events.Paste):
                    paste(self._query, event)
                elif event.key in ("escape", "ctrl+c"):
                    return True
                elif event.key in ("up", "enter"):
                    search.step(-1)
                elif event.key == "down":
                    search.step(1)
                else:
                    edit(self._query, event)
                if self._query.text != search.query:
                    search.find(self._query.text)
        finally:
            search.end()
            self._search = None
            self._footer.showing_shortcuts = False
            self.redraw()

    async def ask(self, question: str, *, default: bool, drop_typeahead: bool = False) -> bool:
        self._question = question
        self._input_shown = True
        # What led to the question is in the transcript.
        self._tabs.close()
        self._answer.reset()
        try:
            self.redraw()
            if drop_typeahead:
                # The provider disclosure or merge preview must accompany the question.
                self.transcript.follow()
            # `App.wait_for_refresh` asserts here because `run_async` leaves the app's task unset,
            # and the screen's own can return before the question is painted.
            painted = asyncio.Event()
            painted_at = 0.0

            def note_paint() -> None:
                # Not once this task resumes: the first key of an answer can come before that.
                nonlocal painted_at
                painted_at = time.monotonic()
                painted.set()

            self.call_after_refresh(note_paint)
            await painted.wait()
            # Key events may still be in Textual's event queue when consent becomes visible.
            since = painted_at if default or drop_typeahead else 0
            result = await self._read_answer(since=since)
            if result is None:
                return False
            answer = result.strip().lower()
            return answer in ("y", "yes") if answer else default
        finally:
            self._question = ""
            self.redraw()

    async def _next_key(self, buf: Buffer, *, since: float = 0) -> events.Key | None:
        """The next key pressed after `since`, with what is pasted before it put into `buf`.

        Returns `None` when `pause` ends the reading.
        """
        while True:
            self.redraw()
            event = await self._keys.get()
            if event is None:
                return None
            if event.time < since:
                continue
            if isinstance(event, events.Key):
                return event
            self._footer.showing_shortcuts = False
            paste(buf, event)

    async def _read_answer(self, *, since: float) -> str | None:
        """Read the answer to a question. Returns `None` when paused or discarded with Ctrl-C."""
        while True:
            event = await self._next_key(self._answer, since=since)
            if event is None:
                return None
            if event.key == "enter":
                return self._submit(self._answer)
            if event.key == "ctrl+c":
                self._answer.reset()
                return None
            if event.key == "ctrl+d":
                raise EOFError
            edit(self._answer, event)

    async def _read_input(self) -> str | None:
        """Read the analyst's next line. Returns `None` when paused or cleared with Ctrl-C."""
        while True:
            event = await self._next_key(self._editor)
            if event is None:
                return None
            shortcuts = self._footer.showing_shortcuts
            self._footer.showing_shortcuts = False
            if self._menu.press(event.key):
                continue
            if event.key == "enter":
                return self._submit(self._editor, keep_in_history=True)
            if event.key == "ctrl+c":
                if self._activity.interrupt():
                    continue
                self._editor.reset()
                return None
            if event.key == "ctrl+d" and not self._editor.text:
                raise EOFError
            if event.key == "ctrl+f":
                if not await self._find(""):
                    return None
            else:
                self._navigate_or_edit(event, shortcuts_shown=shortcuts)

    def _submit(self, buf: Buffer, *, keep_in_history: bool = False) -> str:
        line = buf.text
        buf.reset(append_to_history=keep_in_history)
        self.redraw()
        return line

    def _navigate_or_edit(self, event: events.Key, *, shortcuts_shown: bool) -> None:
        """Use a key to switch tabs, leave, show shortcuts or browse history, or else to edit."""
        key, draft = event.key, self._editor
        if key == "ctrl+j" or (key in ("left", "right") and not draft.text):
            self._tabs.switch(-1 if key == "left" else 1)
        elif key == "escape":
            self._leave()
        elif event.character == "?" and not draft.text:
            self._footer.showing_shortcuts = not shortcuts_shown
        elif key in ("up", "down"):
            if key == "up":
                draft.history_backward()
            else:
                draft.history_forward()
            # A recalled command must not open completions that take the next arrow key.
            self._menu.close()
        else:
            edit(draft, event)

    def _leave(self) -> None:
        """Close the agent view, or interrupt the chat turn while there is no draft."""
        if self._tabs.job is not None:
            self._tabs.close()
        elif not self._editor.text:
            self._activity.interrupt()
