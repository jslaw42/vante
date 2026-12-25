"""The transcript on screen: one widget per entry, following new output."""

from typing import cast, override

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.text import Text
from textual.containers import VerticalScroll
from textual.message import Message
from textual.reactive import Reactive
from textual.widget import Widget
from textual.widgets import Static

from vante.transcript._entries import AnalystMessage, ReplyBlock

# Long sessions stay responsive by keeping only the newest entries as widgets.
_MOUNTED_ENTRIES = 500


class BusyIndicator(Static):
    """The temporary busy indicator and reasoning rows, never a retained transcript entry."""


class FollowingScroll(VerticalScroll):
    """Stays at the newest content at the bottom unless the analyst scrolled up."""

    def on_mount(self) -> None:
        self.anchor()

    @override
    def set_reactive[T](self, reactive: Reactive[T], value: T) -> None:
        # Textual scrolls an anchored view that isn't full to a negative offset, which drops the
        # header to the bottom: https://github.com/Textualize/textual/issues/6652
        if reactive in (Widget.scroll_y, Widget.scroll_target_y) and cast(float, value) < 0:
            value = cast(T, 0)
        super().set_reactive(reactive, value)


class TranscriptView(FollowingScroll, can_focus=False):
    """One reflowable widget per entry, following new output unless the analyst scrolled up."""

    class Unseen(Message):
        """The number of entries below the analyst's reading position changed."""

    def __init__(self) -> None:
        super().__init__()
        self._busy: BusyIndicator | None = None
        self.unseen = 0
        self._trimmed = Static(Text("earlier messages trimmed", style="dim"))

    @property
    def following(self) -> bool:
        """Whether new output scrolls into view, which stops once the analyst scrolls up."""
        # Textual releases the anchor on scrolling and restores it at the bottom.
        return not self._anchor_released

    def follow(self) -> None:
        """Jump to the newest entry and follow new output again."""
        self.scroll_end(animate=False)
        self._set_unseen(0)

    @override
    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if self.following:
            self._set_unseen(0)
            self._trim()

    def _set_unseen(self, count: int) -> None:
        if count != self.unseen:
            self.unseen = count
            self.post_message(self.Unseen())

    def _append(self, entry: Static) -> None:
        # Scrolling a transcript that still fits releases the anchor without leaving the bottom.
        if not self.following and (self.scroll_y >= self.max_scroll_y or not self.max_scroll_y):
            self.scroll_end(animate=False)
        self.mount(entry)
        if self.following:
            self._trim()
        else:
            self._set_unseen(self.unseen + 1)

    def show_busy(self, activity: str, thoughts: str) -> None:
        """Keep live output at the start of the turn, even as reply blocks arrive.

        `thoughts` is the reasoning behind `activity` and never shows without it.
        """
        if not activity:
            if self._busy is not None:
                # Removal finishes on a later frame; blank it so nothing reads stale rows meanwhile.
                self._busy.update(Text())
                self._busy.remove()
                self._busy = None
            return
        text = Text(activity)
        if thoughts:
            text.append(f"\n{thoughts}", style="dim")
        if self._busy is None:
            self._busy = BusyIndicator(text)
            self.mount(self._busy)
        elif self._busy.content != text:
            self._busy.update(text)

    @property
    def entries(self) -> list[Static]:
        """The mounted entries, oldest first, without the trimmed line or the busy indicator."""
        return [
            child
            for child in self.children
            if isinstance(child, Static)
            and child is not self._trimmed
            and not isinstance(child, BusyIndicator)
        ]

    @property
    def trimmed(self) -> bool:
        """Whether older entries were dropped from the mounted transcript."""
        return self._trimmed.is_attached

    def _trim(self) -> None:
        """Drop the oldest entries, but never from under a held reading position."""
        entries = self.entries
        excess = len(entries) - _MOUNTED_ENTRIES
        if excess <= 0:
            return
        self.remove_children(entries[:excess])
        if not self._trimmed.is_attached:
            self.mount(self._trimmed, before=0)

    def header(self, banner: RenderableType) -> None:
        self._append(Static(banner, markup=False))

    def analyst_message(self, message: Text) -> None:
        entry = Static(AnalystMessage(message), classes="analyst")
        entry.styles.margin = (1, 0)
        self._append(entry)

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        if not block.parsed:
            return False
        self._append(Static(ReplyBlock(block, first), classes="reply"))
        return True

    def notice(self, line: RenderableType) -> None:
        self._append(Static(line, markup=False, classes="notice"))

    def command_output(self, renderable: RenderableType) -> None:
        self._append(Static(renderable, markup=False))

    def turn_timing(self, line: RenderableType) -> None:
        entry = Static(line, markup=False, classes="notice")
        # A margin rather than a blank row collapses against the entry above it.
        entry.styles.margin = (1, 0, 0, 0)
        self._append(entry)
