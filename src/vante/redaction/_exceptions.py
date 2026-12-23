"""Rewrite exceptions so that neither they nor what they chain show a secret (ADR-0014)."""

import traceback
from typing import Any

from vante.redaction._redactor import Redactor, display_text, unprintable_placeholder

# Set through these, the built-in fields change even if a class overrides or freezes them.
_ARGS: Any = vars(BaseException)["args"]
_OS_ERROR_FIELDS: tuple[Any, ...] = tuple(
    vars(OSError)[name] for name in ("strerror", "filename", "filename2")
)


class RedactedError(Exception):
    """An error whose own message couldn't be redacted in place, replaced by its redacted text,
    or by its type if it has none."""

    __module__ = "vante.redaction"  # tracebacks show it, and it is where to import it from


def rewrite_exception(error: BaseException, redactor: Redactor) -> BaseException:
    """Redact secrets from `error`, its notes and the exceptions it chains, in place.

    Returns `error` itself when its text is now clean, else a `RedactedError` with the
    redacted text, for exceptions whose message is computed from state that can't be
    rewritten (such as a pydantic `ValidationError`), or with only the type of an error that
    can't be shown. Never raises an `Exception` because of what `error` holds: that would show
    `error` unredacted, as its context.
    """
    if redactor.is_empty:
        return error
    try:
        _redact_in_place(error, redactor, set())
        safe = _replace_unredactable(error, redactor)
        # Last, the whole traceback as it would be shown, for anything the rest didn't reach.
        shown = "".join(traceback.format_exception(safe))
    except Exception:  # noqa: BLE001 - it may hold a secret, so only the type is shown
        return RedactedError(redactor.redact_text(unprintable_placeholder(error)))
    if redactor.redact_text(shown) != shown:
        return RedactedError(redactor.redact_text(shown).strip())
    return safe


def _replace_unredactable(error: BaseException, redactor: Redactor) -> BaseException:
    """`error`, or a `RedactedError` in its place if it may still show a secret; a group
    with any such member is copied with that member replaced."""
    if isinstance(error, BaseExceptionGroup):
        error = _replace_members(error, redactor)
    if not _may_show_secret(error, redactor):
        return error
    message = redactor.redact_text(display_text(error)).strip()
    replacement = RedactedError(f"{type(error).__name__}: {message}")
    notes = redactor.redact_value(getattr(error, "__notes__", None))
    for note in notes if isinstance(notes, list | tuple) else ():
        replacement.add_note(redactor.redact_text(display_text(note)))
    return replacement.with_traceback(error.__traceback__)


def _replace_members(
    error: BaseExceptionGroup[BaseException], redactor: Redactor
) -> BaseExceptionGroup[BaseException]:
    members = [_replace_unredactable(member, redactor) for member in error.exceptions]
    if all(new is old for new, old in zip(members, error.exceptions, strict=True)):
        return error
    group = error.derive(members)
    # `derive` copies none of these; `split` and `subgroup` do the same by hand.
    group.__cause__, group.__context__ = error.__cause__, error.__context__
    group.__suppress_context__ = error.__suppress_context__
    if hasattr(error, "__notes__"):
        group.__notes__ = error.__notes__
    return group.with_traceback(error.__traceback__)


def _redact_in_place(error: BaseException, redactor: Redactor, seen: set[int]) -> None:
    if id(error) in seen:
        return
    seen.add(id(error))
    _redact_fields(error, redactor)
    if isinstance(error, BaseExceptionGroup):
        for inner in error.exceptions:
            _redact_in_place(inner, redactor, seen)
    for linked in (error.__cause__, error.__context__):
        if linked is None:
            continue
        _redact_in_place(linked, redactor, seen)
        if _may_show_secret(linked, redactor):
            # A chained exception that may still show a secret is dropped, not shown.
            error.__cause__ = None
            error.__suppress_context__ = True


def _redact_fields(error: BaseException, redactor: Redactor) -> None:
    """Redact the arguments, attributes and notes of `error` itself."""
    _ARGS.__set__(error, tuple(redactor.redact_value(arg) for arg in _ARGS.__get__(error)))
    attributes = vars(error)
    for name, value in list(attributes.items()):
        if isinstance(value, str):
            safe = redactor.redact_text(value)
            try:
                setattr(error, name, safe)
            except Exception:  # noqa: BLE001 - such as a frozen dataclass's; set it directly
                attributes[name] = safe
    if isinstance(error, OSError):
        for field in _OS_ERROR_FIELDS:
            value = field.__get__(error)
            if isinstance(value, str):
                field.__set__(error, redactor.redact_text(value))
    notes = attributes.get("__notes__")
    if isinstance(notes, list):
        attributes["__notes__"] = [redactor.redact_value(note) for note in notes]


def _may_show_secret(error: BaseException, redactor: Redactor) -> bool:
    """Whether `error` shows a secret, or can't be shown and so may hold one."""
    try:
        shown = "".join(traceback.format_exception_only(error))
    except Exception:  # noqa: BLE001 - it may hold a secret, so it isn't logged
        return True
    return redactor.redact_text(shown) != shown
