"""The owner of the process-wide `Redactor`.

One redactor covers everything that isn't handed its own: logs, warnings, uncaught errors, the
error text shown to the analyst, and what the store and the agents write. Only this module holds
it. Others read it with `process_redactor` each time they need it, since `configure_redactor`
replaces it, and add to it with `sync_redactor` and `register_secret`. Tests put their own in its
place with `using_redactor`.
"""

import threading
from collections.abc import Generator
from contextlib import contextmanager

from vante.config import Config
from vante.redaction._exceptions import rewrite_exception
from vante.redaction._hooks import (
    RecordFilter,
    filter_root_logger,
    redact_log_records,
    redact_uncaught_errors,
    redact_warnings,
)
from vante.redaction._redactor import Redactor

_lock = threading.Lock()
_current = Redactor()
_hooks_installed = False


def process_redactor() -> Redactor:
    """The single `Redactor` for this process."""
    return _current


def _replace(redactor: Redactor) -> Redactor:
    """Make `redactor` the process's and return the one it replaces."""
    global _current
    with _lock:
        previous, _current = _current, redactor
    return previous


@contextmanager
def using_redactor(redactor: Redactor) -> Generator[Redactor]:
    """Make `redactor` the process `Redactor` inside the block, for tests.

    Afterwards the one before it is back, even if the block configured another.
    """
    previous = _replace(redactor)
    try:
        yield redactor
    finally:
        _replace(previous)


def configure_redactor(config: Config) -> Redactor:
    """Build and install the process `Redactor` from `config` and return it."""
    redactor = Redactor.from_config(config)
    _replace(redactor)
    install_logging_redaction()
    return redactor


def sync_redactor(config: Config) -> Redactor:
    """Add `config`'s secrets to the process `Redactor` and return it."""
    redactor = process_redactor()
    redactor.add_config(config)
    install_logging_redaction()
    return redactor


def register_secret(key: str, value: str) -> None:
    """Register a secret resolved during the process (such as from the OS keychain)."""
    install_logging_redaction()
    process_redactor().add(key, value)


class RedactingFilter(RecordFilter):
    """`logging.Filter` that redacts secrets from every log record's message, args and traceback.

    Pass a specific `Redactor` to isolate a handler, or omit it to follow `process_redactor()`.
    """

    def __init__(self, redactor: Redactor | None = None) -> None:
        super().__init__(process_redactor if redactor is None else lambda: redactor)


_root_filter = RedactingFilter()


def install_logging_redaction() -> None:
    """Install process-wide logging, warnings and uncaught-error redaction (idempotent).

    Wraps the stdlib `LogRecord` factory once so records emitted on any logger — including child
    loggers, third-party libraries and handlers added later — are redacted before any handler
    formats them, and attaches `RedactingFilter` to root handlers for any extra attributes.
    Also wraps `warnings.formatwarning`, so a printed or logged warning is redacted too, and
    `sys.excepthook`, `threading.excepthook` and `sys.unraisablehook`, so an error nothing
    catches is redacted before it is shown.
    """
    global _hooks_installed
    with _lock:
        if not _hooks_installed:
            redact_log_records(process_redactor)
            redact_warnings(process_redactor)
            _hooks_installed = True
        redact_uncaught_errors(process_redactor)
        filter_root_logger(_root_filter)


def redact_exception(error: BaseException, redactor: Redactor | None = None) -> BaseException:
    """Redact secrets from `error`, its notes and the exceptions it chains, in place.

    Uses the process `Redactor` unless given another. Returns `error` itself when its text is
    now clean, else a `RedactedError` to raise or show instead.
    """
    return rewrite_exception(error, redactor if redactor is not None else process_redactor())


@contextmanager
def redacting_errors(redactor: Redactor | None = None) -> Generator[None]:
    """Redact secrets from any exception raised inside, keeping its type where possible.

    The one boundary for error text shown to the analyst or handed to an agent (ADR-0014):
    see `redact_exception`.
    """
    try:
        yield
    except Exception as error:
        replacement = redact_exception(error, redactor)
        if replacement is not error:
            raise replacement from None
        raise
