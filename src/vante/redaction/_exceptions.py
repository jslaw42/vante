"""Rewrite exceptions so that neither they nor what they chain show a secret (ADR-0014)."""

import traceback

from vante.redaction._redactor import Redactor


class RedactedError(Exception):
    """An error whose own message couldn't be redacted in place, replaced by its redacted text."""

    __module__ = "vante.redaction"  # tracebacks show it, and it is where to import it from


def rewrite_exception(error: BaseException, redactor: Redactor) -> BaseException:
    """Redact secrets from `error`, its notes and the exceptions it chains, in place.

    Returns `error` itself when its text is now clean, else a `RedactedError` with the
    redacted text, for exceptions whose message is computed from state that can't be
    rewritten (such as a pydantic `ValidationError`).
    """
    if redactor.is_empty:
        return error
    _redact_in_place(error, redactor, set())
    safe = _replace_unredactable(error, redactor)
    # Last, the whole traceback as it would be shown, for anything the rest didn't reach.
    shown = _formatted(safe)
    if redactor.redact_text(shown) != shown:
        return RedactedError(redactor.redact_text(shown).strip())
    return safe


def _replace_unredactable(error: BaseException, redactor: Redactor) -> BaseException:
    """`error`, or a `RedactedError` in its place if its text still shows a secret; a group
    with any such member is copied with that member replaced."""
    if isinstance(error, BaseExceptionGroup):
        error = _replace_members(error, redactor)
    if not _shows_secret(error, redactor):
        return error
    try:
        message = str(error)
    except Exception:  # noqa: BLE001 - whatever `__str__` raises; `error` itself is shown
        message = repr(error.args)
    replacement = RedactedError(f"{type(error).__name__}: {redactor.redact_text(message).strip()}")
    for note in getattr(error, "__notes__", None) or ():
        replacement.add_note(redactor.redact_text(str(note)))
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
        if _shows_secret(linked, redactor):
            # A chained exception that still shows a secret is dropped, not shown.
            error.__cause__ = None
            error.__suppress_context__ = True


def _redact_fields(error: BaseException, redactor: Redactor) -> None:
    """Redact the arguments, attributes and notes of `error` itself."""
    error.args = tuple(redactor.redact_value(arg) for arg in error.args)
    for name, value in list(vars(error).items()):
        if isinstance(value, str):
            setattr(error, name, redactor.redact_text(value))
    if isinstance(error, OSError):
        for name in ("strerror", "filename", "filename2"):
            value = getattr(error, name)
            if isinstance(value, str):
                setattr(error, name, redactor.redact_text(value))
    notes = getattr(error, "__notes__", None)
    if isinstance(notes, list):
        error.__notes__ = [redactor.redact_value(note) for note in notes]


def _shows_secret(error: BaseException, redactor: Redactor) -> bool:
    shown = _shown(error)
    return redactor.redact_text(shown) != shown


def _formatted(error: BaseException) -> str:
    try:
        return "".join(traceback.format_exception(error))
    except Exception:  # noqa: BLE001 - as in `_shown`
        return _shown(error)


def _shown(error: BaseException) -> str:
    try:
        return "".join(traceback.format_exception_only(error))
    except Exception:  # noqa: BLE001 - whatever `__str__` raises; `error` itself is shown
        return repr(error.args)
