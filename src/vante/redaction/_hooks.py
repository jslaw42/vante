"""Hooks that redact log records, warnings and uncaught errors before anything shows them.

They are given a function that returns the redactor to use, and call it every time, so a
redactor replaced later applies at once. `vante.redaction._process` installs them; they never
import it.
"""

import logging
import sys
import threading
import warnings
from collections.abc import Callable
from types import TracebackType
from typing import Any, override

from vante.redaction._exceptions import rewrite_exception
from vante.redaction._redactor import Redactor, unprintable_placeholder

type CurrentRedactor = Callable[[], Redactor]

_EXC_FORMATTER = logging.Formatter()
_STANDARD_LOG_ATTRS = frozenset(logging.makeLogRecord({}).__dict__)


class RecordFilter(logging.Filter):
    """Redacts secrets from every log record's message, args, traceback and extra fields."""

    def __init__(self, current: CurrentRedactor) -> None:
        super().__init__()
        self._current = current

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        _redact_log_record(record, self._current())
        return True


def _redact_log_record(record: logging.LogRecord, redactor: Redactor) -> None:
    if redactor.is_empty:
        return
    safe = redactor.redact_text(_log_message(record))
    # Structured handlers can serialize unused arguments as well as the message.
    record.msg, record.args = safe, ()
    if record.exc_text is not None:
        record.exc_text = redactor.redact_text(record.exc_text)
    if isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
        try:
            formatted = _EXC_FORMATTER.formatException(record.exc_info)
        except Exception:  # noqa: BLE001 - logging it here would recurse
            formatted = unprintable_placeholder(record.exc_info[1])
        # Exception reprs can include payload bytes omitted by formatException.
        record.exc_text = redactor.redact_text(formatted)
        record.exc_info = None
    if isinstance(record.stack_info, str):
        record.stack_info = redactor.redact_text(record.stack_info)
    _redact_log_fields(record, redactor)


def _redact_log_fields(record: logging.LogRecord, redactor: Redactor) -> None:
    for key, val in list(record.__dict__.items()):
        if key in _STANDARD_LOG_ATTRS:
            if isinstance(val, str):
                record.__dict__[key] = redactor.redact_text(val)
        else:
            safe_key = redactor.redact_text(key)
            if safe_key != key:
                del record.__dict__[key]
            record.__dict__[safe_key] = redactor.redact_value(val)


def _log_message(record: logging.LogRecord) -> str:
    """The record's message, even from a malformed log call, which must not raise here.

    This runs in the record factory, before logging's own handling of such errors, which would
    print the unformatted message and arguments unredacted.
    """
    try:
        return record.getMessage()
    except Exception as error:  # noqa: BLE001 - logging it here would recurse
        try:
            return f"{record.msg} [log arguments {record.args!r} don't fit: {error}]"
        except Exception:  # noqa: BLE001 - logging it here would recurse
            return f"[unprintable log message from {record.pathname}:{record.lineno}]"


class _LogFields(dict[str, Any]):
    """Logger.makeRecord writes extra fields here after the record factory returns."""

    def __init__(self, fields: dict[str, Any], current: CurrentRedactor) -> None:
        super().__init__(fields)
        self._current = current

    @override
    def __setitem__(self, key: str, value: Any) -> None:
        if key not in _STANDARD_LOG_ATTRS:
            redactor = self._current()
            key = redactor.redact_text(key)
            value = redactor.redact_value(value)
        super().__setitem__(key, value)

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        # By default, unpickling would set the fields before `_current` exists.
        return _restored_log_fields, (dict(self), self._current)


def _restored_log_fields(fields: dict[str, Any], current: CurrentRedactor) -> _LogFields:
    """A pickled record's fields, redacted again: this process may know more secrets."""
    restored = _LogFields({}, current)
    for key, value in fields.items():
        restored[key] = value
    return restored


def redact_log_records(current: CurrentRedactor) -> None:
    """Wrap the `LogRecord` factory, so records on any logger are redacted as they are made."""
    previous_factory = logging.getLogRecordFactory()

    def _redacting_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous_factory(*args, **kwargs)
        # A logger with its own `RecordFilter` redacts the record as it handles it, after any
        # filter before it, such as egress's, which strips the query from httpx's and httpx2's
        # URL arguments: flattening them here would hide those.
        if not _redacts_itself(record.name):
            _redact_log_record(record, current())
        if not current().is_empty:
            record.__dict__ = _LogFields(record.__dict__, current)
        return record

    logging.setLogRecordFactory(_redacting_record_factory)


def _redacts_itself(name: str) -> bool:
    """Whether the logger `name` runs a `RecordFilter` on the records it handles."""
    # Look it up without `getLogger`, which would create a logger for any record's name.
    logger = logging.Logger.manager.loggerDict.get(name)
    filters = logger.filters if isinstance(logger, logging.Logger) else ()
    return any(isinstance(f, RecordFilter) for f in filters)


def filter_root_logger(record_filter: RecordFilter) -> None:
    """Attach `record_filter` to the root logger and its handlers, once each."""
    root = logging.getLogger()
    for target in (root, *root.handlers):
        if record_filter not in target.filters:
            target.addFilter(record_filter)


def redact_warnings(current: CurrentRedactor) -> None:
    """Wrap `warnings.formatwarning`, which both the default `showwarning` and
    `logging.captureWarnings` format through."""
    previous_formatwarning = warnings.formatwarning

    def _redacting_formatwarning(
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        line: str | None = None,
    ) -> str:
        shown = previous_formatwarning(message, category, filename, lineno, line)
        return current().redact_text(shown)

    # ty types the module attribute as that one function, not as its signature.
    warnings.formatwarning = _redacting_formatwarning  # ty: ignore[invalid-assignment]


_REDACTING_HOOK = "_vante_redacting"
"""Marks an excepthook as vante's, so one that something else replaced is wrapped again."""


def redact_uncaught_errors(current: CurrentRedactor) -> None:
    """Wrap `sys.excepthook`, `threading.excepthook` and `sys.unraisablehook`, unless they
    are wrapped already."""
    if not getattr(sys.excepthook, _REDACTING_HOOK, False):
        previous_hook = sys.excepthook

        def _redacting_excepthook(
            kind: type[BaseException], value: BaseException, tb: TracebackType | None
        ) -> None:
            safe = _redacted_uncaught(value, tb, current())
            previous_hook(type(safe), safe, safe.__traceback__)

        setattr(_redacting_excepthook, _REDACTING_HOOK, True)
        sys.excepthook = _redacting_excepthook
    if not getattr(threading.excepthook, _REDACTING_HOOK, False):
        previous_thread_hook = threading.excepthook

        def _redacting_thread_excepthook(args: threading.ExceptHookArgs) -> None:
            if args.exc_value is not None:
                safe = _redacted_uncaught(args.exc_value, args.exc_traceback, current())
                args = threading.ExceptHookArgs([type(safe), safe, safe.__traceback__, args.thread])
            previous_thread_hook(args)

        setattr(_redacting_thread_excepthook, _REDACTING_HOOK, True)
        threading.excepthook = _redacting_thread_excepthook
    if not getattr(sys.unraisablehook, _REDACTING_HOOK, False):
        previous_unraisable_hook = sys.unraisablehook

        def _redacting_unraisablehook(args: Any) -> None:
            previous_unraisable_hook(_redacted_unraisable(args, current()))

        setattr(_redacting_unraisablehook, _REDACTING_HOOK, True)
        sys.unraisablehook = _redacting_unraisablehook


def _redacted_unraisable(args: Any, redactor: Redactor) -> Any:
    """`sys.UnraisableHookArgs` redacted: the error, the message and the object it names.

    The object can't be rewritten, so one whose repr shows a secret is named by its
    redacted repr in the message instead.
    """
    error, tb, message, culprit = args.exc_value, args.exc_traceback, args.err_msg, args.object
    if error is not None:
        error = _redacted_uncaught(error, tb, redactor)
        tb = error.__traceback__
    if culprit is not None:
        try:
            shown = repr(culprit)
        except Exception:  # noqa: BLE001 - whatever a repr raises; the error itself is shown
            shown = unprintable_placeholder(culprit)
        if redactor.redact_text(shown) != shown:
            message = f"{message or 'Exception ignored in'}: {redactor.redact_text(shown)}"
            culprit = None
    if message is not None:
        message = redactor.redact_text(message)
    kind = args.exc_type if error is args.exc_value else type(error)
    return type(args)((kind, error, tb, message, culprit))


def _redacted_uncaught(
    error: BaseException, tb: TracebackType | None, redactor: Redactor
) -> BaseException:
    """`error` redacted for an excepthook, keeping the traceback it was raised with."""
    safe = rewrite_exception(error, redactor)
    return safe if safe is error else safe.with_traceback(tb)
