"""The line-editing keys shared by the input, answers and the search query."""

from collections.abc import Callable, Mapping

from prompt_toolkit.buffer import Buffer
from textual import events


def _delete_word(buf: Buffer) -> None:
    buf.delete_before_cursor(-(buf.document.find_start_of_previous_word(WORD=True) or 0))


def _previous_word(buf: Buffer) -> None:
    buf.cursor_position += buf.document.find_previous_word_beginning() or 0


def _next_word(buf: Buffer) -> None:
    buf.cursor_position += buf.document.find_next_word_ending() or 0


def _line_start(buf: Buffer) -> None:
    buf.cursor_position = 0


def _line_end(buf: Buffer) -> None:
    buf.cursor_position = len(buf.text)


def _delete_to_start(buf: Buffer) -> None:
    buf.delete_before_cursor(buf.cursor_position)


def _delete_to_end(buf: Buffer) -> None:
    buf.delete(len(buf.text))


_EDITS: Mapping[str, Callable[[Buffer], object]] = {
    "ctrl+w": _delete_word,
    "ctrl+t": Buffer.swap_characters_before_cursor,
    "ctrl+left": _previous_word,
    "ctrl+right": _next_word,
    "home": _line_start,
    "ctrl+a": _line_start,
    "end": _line_end,
    "ctrl+e": _line_end,
    "left": Buffer.cursor_left,
    "ctrl+b": Buffer.cursor_left,
    "right": Buffer.cursor_right,
    "ctrl+f": Buffer.cursor_right,
    "delete": Buffer.delete,
    "ctrl+d": Buffer.delete,
    "backspace": Buffer.delete_before_cursor,
    "ctrl+u": _delete_to_start,
    "ctrl+k": _delete_to_end,
}


def edit(buf: Buffer, event: events.Key) -> None:
    """Apply one key to `buf`. A key that neither edits nor prints does nothing."""
    apply = _EDITS.get(event.key)
    if apply is not None:
        apply(buf)
    elif event.is_printable and event.character is not None:
        buf.insert_text(event.character)


def paste(buf: Buffer, event: events.Paste) -> None:
    """Insert pasted text as one line."""
    buf.insert_text(event.text.replace("\r", "").replace("\n", " "))
