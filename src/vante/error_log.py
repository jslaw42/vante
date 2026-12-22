"""The error log: unexpected errors vante only shows as a message, with their tracebacks.

It is a file in the analyst's user-local state, outside any project, because a project is meant
to be handed over (ADR-0014). Nothing sends it anywhere (ADR-0010). Secrets are redacted before
a record is written, only the owner can read it, and its size is bounded.
"""

import logging
import os
from collections.abc import Mapping
from contextlib import suppress
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import override

from vante import __version__
from vante.config import user_state_dir
from vante.redaction import RedactingFilter

MAX_BYTES = 1_000_000
"""How large the log gets before it becomes a backup."""

BACKUPS = 2
"""How many earlier logs are kept, as ``vante.log.1`` and so on."""

MAX_ENTRY = 50_000
"""How many characters one entry can have: an error's message can quote a whole response."""


def error_log_path(env: Mapping[str, str] | None = None) -> Path:
    """Where the error log lives: ``$XDG_STATE_HOME/vante/vante.log``, else
    ``~/.local/state/vante/vante.log``. `env` defaults to the process environment."""
    return user_state_dir(env) / "vante.log"


def install_error_log() -> None:
    """Send errors from every logger to the error log.

    With a handler on the root logger, logging doesn't fall back to printing records on stderr,
    which would disturb the session's display. Warnings are dropped: a library's can quote what
    it was working on. Replaces an error log installed earlier.
    """
    remove_error_log()
    logging.getLogger().addHandler(_ErrorLogHandler(error_log_path()))


def remove_error_log() -> None:
    """Stop writing the error log (for test isolation)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, _ErrorLogHandler):
            root.removeHandler(handler)
            handler.close()


class _ErrorLogHandler(RotatingFileHandler):
    """Writes the error log, opening it for each record.

    Several vante processes share the file, so one that kept it open would go on writing to a
    log that another has made a backup.
    """

    def __init__(self, path: Path) -> None:
        super().__init__(
            path,
            maxBytes=MAX_BYTES,
            backupCount=BACKUPS,
            encoding="utf-8",
            errors="backslashreplace",
            delay=True,  # no file until there is something to log
        )
        self.setLevel(logging.ERROR)
        self.addFilter(RedactingFilter())
        self.setFormatter(_EntryFormatter())

    @override
    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        if self.stream is not None:
            # Closing writes again what a full disk refused, so it can fail the same way.
            with suppress(OSError):
                self.stream.close()
            self.stream = None

    @override
    def _open(self) -> TextIOWrapper:
        path = Path(self.baseFilename)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return open(path, "a", encoding=self.encoding, errors=self.errors, opener=_open_private)

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        """Drop a record that can't be written: logging would print the failure and the record
        over the session's display, and a full disk is no reason to stop."""


class _EntryFormatter(logging.Formatter):
    """One entry: a line saying when, where and in which version, then the traceback."""

    def __init__(self) -> None:
        super().__init__(
            f"%(asctime)s %(levelname)s vante {__version__} %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S %z",
        )

    @override
    def format(self, record: logging.LogRecord) -> str:
        # The handler's filter has redacted the record, so a cut can't leave part of a secret.
        entry = super().format(record)
        left_out = len(entry) - MAX_ENTRY
        if left_out <= 0:
            return entry
        half = MAX_ENTRY // 2
        return f"{entry[:half]}\n[{left_out} characters left out]\n{entry[-half:]}"


def _open_private(path: str, flags: int) -> int:
    descriptor = os.open(path, flags, 0o600)
    os.fchmod(descriptor, 0o600)  # the file may exist with wider permissions
    return descriptor
