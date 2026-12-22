"""Redact configured and keychain secrets before storage or output (ADR-0014).

Every secret value of at least `MIN_SECRET_LENGTH` characters is replaced with
``[REDACTED:<config key>]``, matching longest values first, also where a URL
percent-encodes it. Secrets that overlap in the text are redacted together, as one run.
This module is framework-free (ADR-0005) so the store, runner, logging and LangGraph
checkpoint serializer can all share one `Redactor`.
"""

import logging
import re
import sys
import threading
import traceback
import warnings
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import TracebackType
from typing import Any, override
from urllib.parse import quote, unquote

from pydantic import AnyUrl, BaseModel, JsonValue, SecretStr

from vante.config import Config

MIN_SECRET_LENGTH = 8
"""Secrets shorter than this aren't redacted, so ordinary text isn't mangled (ADR-0014)."""


@dataclass(frozen=True, slots=True)
class _Secret:
    text: re.Pattern[str]
    data: re.Pattern[bytes]
    placeholder: str


@dataclass(frozen=True, slots=True)
class _Compiled:
    pattern: re.Pattern[str] | None
    byte_pattern: re.Pattern[bytes] | None = None
    secrets: tuple[_Secret, ...] = ()
    """Each secret's own patterns, in `pattern`'s order, to name the one a match is of."""
    overlap: int = 0
    """How many bytes one match can span, less one: what a chunk boundary can split."""

    def text_placeholder(self, match: re.Match[str]) -> str:
        # The first secret matching the whole text is the alternative `pattern` chose.
        # Capturing groups would say which directly, but make matching several times slower.
        return next(s.placeholder for s in self.secrets if s.text.fullmatch(match[0]))

    def byte_placeholder(self, match: re.Match[bytes]) -> bytes:
        return next(s.placeholder for s in self.secrets if s.data.fullmatch(match[0])).encode()


_EMPTY = _Compiled(pattern=None)


def _spans[T: (str, bytes)](
    pattern: re.Pattern[T], data: T
) -> Iterator[tuple[int, int, re.Match[T]]]:
    """``(start, end, first match)`` for each run of overlapping secrets in `data`.

    Matches don't overlap, so a secret starting inside another one's match, and ending past
    it, extends the run; the run is redacted whole, under the first secret's key.
    """
    pos = 0
    while (match := pattern.search(data, pos)) is not None:
        start, end = match.span()
        inner = start + 1
        while inner < end:
            if (extension := pattern.match(data, inner)) is not None:
                end = max(end, extension.end())
            inner += 1
        yield start, end, match
        pos = end


def _substituted[T: (str, bytes)](
    pattern: re.Pattern[T], data: T, placeholder: Callable[[re.Match[T]], T]
) -> Iterator[T]:
    """`data` in pieces, with each run `_spans` finds replaced by its `placeholder`."""
    pos = 0
    for start, end, match in _spans(pattern, data):
        yield data[pos:start]
        yield placeholder(match)
        pos = end
    yield data[pos:]


class TextStreamRedactor:
    """Incrementally redact streamed text chunks, holding back enough characters to cover
    the longest secret that could span a chunk boundary."""

    def __init__(self, compiled: _Compiled) -> None:
        self._compiled = compiled
        self._pending = ""

    def feed(self, chunk: str) -> str:
        """Accept the next text `chunk` and return the prefix that is safe to emit now."""
        pattern = self._compiled.pattern
        if pattern is None:
            return chunk
        if not chunk:
            return ""
        data = self._pending + chunk
        # A match starting before the cutoff is wholly in `data`; one after may not be yet.
        cutoff = max(0, len(data) - self._compiled.overlap)
        start = 0
        undecided = cutoff
        parts: list[str] = []
        for span_start, span_end, match in _spans(pattern, data):
            if span_end > cutoff:
                # Another match starting past the cutoff could still extend this span.
                undecided = min(span_start, cutoff)
                break
            parts.append(data[start:span_start])
            parts.append(self._compiled.text_placeholder(match))
            start = span_end
        parts.append(data[start:undecided])
        self._pending = data[max(start, undecided) :]
        return "".join(parts)

    def flush(self) -> str:
        """Redact and return any buffered text remaining at the end of the stream."""
        if not self._pending:
            return ""
        pending = self._pending
        self._pending = ""
        pattern = self._compiled.pattern
        if pattern is None:
            return pending
        return "".join(_substituted(pattern, pending, self._compiled.text_placeholder))


class Redactor:
    """Replaces configured secret values with ``[REDACTED:<config key>]``."""

    def __init__(self, secrets: Mapping[str, str] | None = None) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, str] = {}
        self._compiled: _Compiled = _EMPTY
        if secrets is not None:
            for path, value in secrets.items():
                self._record(path, value)
            self._recompile()

    @classmethod
    def from_config(cls, config: Config) -> "Redactor":
        """Build a `Redactor` from `config`'s secret fields and URL passwords."""
        redactor = cls()
        redactor.add_config(config)
        return redactor

    @property
    def is_empty(self) -> bool:
        """Whether this redactor has no secrets to redact."""
        return self._compiled.pattern is None

    def add(self, key: str, value: str) -> None:
        """Register a secret under its config `key`. Ignore values under 8 characters."""
        if len(value) < MIN_SECRET_LENGTH:
            return
        with self._lock:
            if self._record(key, value):
                self._recompile()

    def add_config(self, config: Config) -> None:
        """Merge the secret fields and URL passwords of `config`.

        Keys held in the OS keychain are added by `vante.keys` as it resolves them.
        """
        with self._lock:
            changed = False
            for path, value in _config_secrets(config):
                changed = self._record(path, value) or changed
            if changed:
                self._recompile()

    def redact_text(self, text: str) -> str:
        """Return `text` with every registered secret replaced by ``[REDACTED:<config key>]``."""
        compiled = self._compiled
        if compiled.pattern is None or not text:
            return text
        return "".join(_substituted(compiled.pattern, text, compiled.text_placeholder))

    def redact_bytes(self, data: bytes) -> bytes:
        """Replace exact UTF-8 secret sequences even in otherwise binary data."""
        compiled = self._compiled
        if compiled.byte_pattern is None:
            return data
        return b"".join(_substituted(compiled.byte_pattern, data, compiled.byte_placeholder))

    def redact_chunks(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """Keep enough undecided bytes for the longest secret spanning a chunk boundary."""
        compiled = self._compiled
        pattern = compiled.byte_pattern
        if pattern is None:
            yield from chunks
            return
        pending = b""
        for chunk in chunks:
            data = pending + chunk
            # A match starting before the cutoff is wholly in `data`; one after may not be yet.
            cutoff = max(0, len(data) - compiled.overlap)
            start = 0
            undecided = cutoff
            out = bytearray()
            for span_start, span_end, match in _spans(pattern, data):
                if span_end > cutoff:
                    # Another match starting past the cutoff could still extend this span.
                    undecided = min(span_start, cutoff)
                    break
                out.extend(data[start:span_start])
                out.extend(compiled.byte_placeholder(match))
                start = span_end
            out.extend(data[start:undecided])
            pending = data[max(start, undecided) :]
            if out:
                yield bytes(out)
        if pending:
            yield b"".join(_substituted(pattern, pending, compiled.byte_placeholder))

    def text_stream(self) -> "TextStreamRedactor":
        """Create an incremental text redactor for streaming text chunks."""
        return TextStreamRedactor(self._compiled)

    def redact_text_chunks(self, chunks: Iterable[str]) -> Iterator[str]:
        """Keep enough undecided characters for the longest secret spanning a chunk boundary."""
        stream = self.text_stream()
        for chunk in chunks:
            safe = stream.feed(chunk)
            if safe:
                yield safe
        tail = stream.flush()
        if tail:
            yield tail

    def redact_json(self, value: JsonValue) -> JsonValue:
        """Recursively redact every string (keys and values) in a JSON value."""
        if self._compiled.pattern is None:
            return value
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_json(item) for item in value]
        if isinstance(value, dict):
            return {self.redact_text(k): self.redact_json(v) for k, v in value.items()}
        return value

    def redact_attributes(self, attributes: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """Return a copy of `attributes` with every string (keys and values) redacted."""
        if self._compiled.pattern is None:
            return dict(attributes)
        return {self.redact_text(k): self.redact_json(v) for k, v in attributes.items()}

    def redact_value(self, value: Any) -> Any:
        """Prepare structured fields for logging without retaining arbitrary objects."""
        if self._compiled.pattern is None:
            return value
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, bytes):
            return self.redact_bytes(value)
        if value is None or type(value) in (bool, int, float):
            return value
        if isinstance(value, dict):
            return {self.redact_value(k): self.redact_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_value(item) for item in value)
        if isinstance(value, set):
            return {self.redact_value(item) for item in value}
        if isinstance(value, frozenset):
            return frozenset(self.redact_value(item) for item in value)
        # A handler may use either str or repr, including inside a container.
        # Retain only the redacted display text for other objects.
        return self.redact_text(str(value))

    def _record(self, path: str, value: str) -> bool:
        if len(value) < MIN_SECRET_LENGTH:
            return False
        existing = self._entries.get(value)
        if existing is not None and existing <= path:
            return False
        self._entries[value] = path
        return True

    def _recompile(self) -> None:
        if not self._entries:
            self._compiled = _EMPTY
            return
        # Longest first, so a secret that starts with another one is matched whole.
        ordered = sorted(self._entries.items(), key=lambda item: (-len(item[0]), item[1]))
        secrets = tuple(
            _Secret(
                re.compile(_text_pattern(value)),
                re.compile(_byte_pattern(value)),
                f"[REDACTED:{path}]",
            )
            for value, path in ordered
        )
        self._compiled = _Compiled(
            re.compile("|".join(secret.text.pattern for secret in secrets)),
            re.compile(b"|".join(secret.data.pattern for secret in secrets)),
            secrets,
            max(_longest_match(value) for value in self._entries) - 1,
        )


def _escapes(char: str) -> list[str]:
    """How a URL may percent-encode `char`, hex digits in either case, or none if it needn't.

    Covers `urllib.parse.quote` whatever its ``safe`` characters, and `quote_plus`, which
    also turns a space into ``+``.
    """
    if quote(char, safe="") == char:
        return []
    escape = "".join(
        "%" + "".join(f"[{d}{d.lower()}]" if d.isalpha() else d for d in f"{byte:02X}")
        for byte in char.encode()
    )
    return [escape, r"\+"] if char == " " else [escape]


def _text_pattern(value: str) -> str:
    """Match `value` as it is or with any of its characters percent-encoded."""
    parts: list[str] = []
    for char in value:
        escapes = _escapes(char)
        parts.append(f"(?:{'|'.join([re.escape(char), *escapes])})" if escapes else re.escape(char))
    return "".join(parts)


def _byte_pattern(value: str) -> bytes:
    """`_text_pattern` for `value`'s UTF-8 bytes."""
    return _text_pattern(value).encode()


def _longest_match(value: str) -> int:
    """The most UTF-8 bytes `_text_pattern(value)` can match: three per encoded byte."""
    return sum(len(char.encode()) * (3 if _escapes(char) else 1) for char in value)


def _config_secrets(value: object, path: tuple[str, ...] = ()) -> Iterator[tuple[str, str]]:
    """Yield `(config_key, secret_value)` for every `SecretStr` and URL password in `value`."""
    if isinstance(value, SecretStr):
        yield ".".join(path), value.get_secret_value()
    elif isinstance(value, AnyUrl):
        if value.password is not None:
            decoded = unquote(value.password)
            # Check the decoded password's length so short passwords like `s@cret`
            # aren't turned into an 8-char secret merely by percent-encoding.
            if len(decoded) >= MIN_SECRET_LENGTH:
                key_path = ".".join(path)
                yield key_path, decoded
                if value.password != decoded:
                    yield key_path, value.password
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _config_secrets(getattr(value, name), (*path, name))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _config_secrets(item, (*path, str(key)))


_EXC_FORMATTER = logging.Formatter()
_STANDARD_LOG_ATTRS = frozenset(logging.makeLogRecord({}).__dict__)


class RedactingFilter(logging.Filter):
    """`logging.Filter` that redacts secrets from every log record's message, args and traceback.

    Pass a specific `Redactor` to isolate a handler, or omit it to follow `process_redactor()`.
    """

    def __init__(self, redactor: Redactor | None = None) -> None:
        super().__init__()
        self._redactor = redactor

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        redactor = self._redactor if self._redactor is not None else process_redactor()
        _redact_log_record(record, redactor)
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
        formatted = _EXC_FORMATTER.formatException(record.exc_info)
        # Exception reprs can include payload bytes omitted by formatException.
        record.exc_text = redactor.redact_text(formatted)
        record.exc_info = None
    if isinstance(record.stack_info, str):
        record.stack_info = redactor.redact_text(record.stack_info)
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


_process_lock = threading.Lock()
_process_redactor = Redactor()
_logging_installed = False
_root_filter = RedactingFilter()


class _LogFields(dict[str, Any]):
    """Logger.makeRecord writes extra fields here after the record factory returns."""

    @override
    def __setitem__(self, key: str, value: Any) -> None:
        if key not in _STANDARD_LOG_ATTRS:
            key = _process_redactor.redact_text(key)
            value = _process_redactor.redact_value(value)
        super().__setitem__(key, value)


def install_logging_redaction() -> None:
    """Install process-wide logging, warnings and uncaught-error redaction (idempotent).

    Wraps the stdlib `LogRecord` factory once so records emitted on any logger — including child
    loggers, third-party libraries and handlers added later — are redacted before any handler
    formats them, and attaches `RedactingFilter` to root handlers for any extra attributes.
    Also wraps `warnings.formatwarning`, so a printed or logged warning is redacted too, and
    `sys.excepthook`, `threading.excepthook` and `sys.unraisablehook`, so an error nothing
    catches is redacted before it is shown.
    """
    global _logging_installed
    with _process_lock:
        if not _logging_installed:
            previous_factory = logging.getLogRecordFactory()

            def _redacting_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
                record = previous_factory(*args, **kwargs)
                # A logger with its own `RedactingFilter` redacts the record as it handles it,
                # after any filter before it, such as egress's, which strips the query from
                # httpx's and httpx2's URL arguments: flattening them here would hide those.
                if not _redacts_itself(record.name):
                    _redact_log_record(record, _process_redactor)
                if not _process_redactor.is_empty:
                    record.__dict__ = _LogFields(record.__dict__)
                return record

            logging.setLogRecordFactory(_redacting_record_factory)
            # Both the default `showwarning` and `logging.captureWarnings` format through it.
            previous_formatwarning = warnings.formatwarning

            def _redacting_formatwarning(
                message: Warning | str,
                category: type[Warning],
                filename: str,
                lineno: int,
                line: str | None = None,
            ) -> str:
                shown = previous_formatwarning(message, category, filename, lineno, line)
                return _process_redactor.redact_text(shown)

            # ty types the module attribute as that one function, not as its signature.
            warnings.formatwarning = _redacting_formatwarning  # ty: ignore[invalid-assignment]
            _logging_installed = True
        _install_excepthooks()
        root = logging.getLogger()
        if _root_filter not in root.filters:
            root.addFilter(_root_filter)
        for handler in root.handlers:
            if _root_filter not in handler.filters:
                handler.addFilter(_root_filter)


def _redacts_itself(name: str) -> bool:
    """Whether the logger `name` runs a `RedactingFilter` on the records it handles."""
    # Look it up without `getLogger`, which would create a logger for any record's name.
    logger = logging.Logger.manager.loggerDict.get(name)
    filters = logger.filters if isinstance(logger, logging.Logger) else ()
    return any(isinstance(f, RedactingFilter) for f in filters)


_REDACTING_HOOK = "_vante_redacting"
"""Marks an excepthook as vante's, so one that something else replaced is wrapped again."""


def _install_excepthooks() -> None:
    if not getattr(sys.excepthook, _REDACTING_HOOK, False):
        previous_hook = sys.excepthook

        def _redacting_excepthook(
            kind: type[BaseException], value: BaseException, tb: TracebackType | None
        ) -> None:
            safe = _redacted_uncaught(value, tb)
            previous_hook(type(safe), safe, safe.__traceback__)

        setattr(_redacting_excepthook, _REDACTING_HOOK, True)
        sys.excepthook = _redacting_excepthook
    if not getattr(threading.excepthook, _REDACTING_HOOK, False):
        previous_thread_hook = threading.excepthook

        def _redacting_thread_excepthook(args: threading.ExceptHookArgs) -> None:
            if args.exc_value is not None:
                safe = _redacted_uncaught(args.exc_value, args.exc_traceback)
                args = threading.ExceptHookArgs([type(safe), safe, safe.__traceback__, args.thread])
            previous_thread_hook(args)

        setattr(_redacting_thread_excepthook, _REDACTING_HOOK, True)
        threading.excepthook = _redacting_thread_excepthook
    if not getattr(sys.unraisablehook, _REDACTING_HOOK, False):
        previous_unraisable_hook = sys.unraisablehook

        def _redacting_unraisablehook(args: Any) -> None:
            previous_unraisable_hook(_redacted_unraisable(args))

        setattr(_redacting_unraisablehook, _REDACTING_HOOK, True)
        sys.unraisablehook = _redacting_unraisablehook


def _redacted_unraisable(args: Any) -> Any:
    """`sys.UnraisableHookArgs` redacted: the error, the message and the object it names.

    The object can't be rewritten, so one whose repr shows a secret is named by its
    redacted repr in the message instead.
    """
    redactor = _process_redactor
    error, tb, message, culprit = args.exc_value, args.exc_traceback, args.err_msg, args.object
    if error is not None:
        error = _redacted_uncaught(error, tb)
        tb = error.__traceback__
    if culprit is not None:
        try:
            shown = repr(culprit)
        except Exception:  # noqa: BLE001 - whatever a repr raises; the error itself is shown
            shown = f"<unprintable {type(culprit).__name__} object>"
        if redactor.redact_text(shown) != shown:
            message = f"{message or 'Exception ignored in'}: {redactor.redact_text(shown)}"
            culprit = None
    if message is not None:
        message = redactor.redact_text(message)
    kind = args.exc_type if error is args.exc_value else type(error)
    return type(args)((kind, error, tb, message, culprit))


def _redacted_uncaught(error: BaseException, tb: TracebackType | None) -> BaseException:
    """`error` redacted for an excepthook, keeping the traceback it was raised with."""
    safe = redact_exception(error, _process_redactor)
    return safe if safe is error else safe.with_traceback(tb)


class RedactedError(Exception):
    """An error whose own message couldn't be redacted in place, replaced by its redacted text."""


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


def redact_exception(error: BaseException, redactor: Redactor | None = None) -> BaseException:
    """Redact secrets from `error`, its notes and the exceptions it chains, in place.

    Returns `error` itself when its text is now clean, else a `RedactedError` with the
    redacted text, for exceptions whose message is computed from state that can't be
    rewritten (such as a pydantic `ValidationError`).
    """
    redactor = redactor if redactor is not None else process_redactor()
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
        members = [_replace_unredactable(member, redactor) for member in error.exceptions]
        if any(new is not old for new, old in zip(members, error.exceptions, strict=True)):
            group = error.derive(members)
            # `derive` copies none of these; `split` and `subgroup` do the same by hand.
            group.__cause__, group.__context__ = error.__cause__, error.__context__
            group.__suppress_context__ = error.__suppress_context__
            if hasattr(error, "__notes__"):
                group.__notes__ = error.__notes__
            error = group.with_traceback(error.__traceback__)
    shown = _shown(error)
    if redactor.redact_text(shown) == shown:
        return error
    try:
        message = str(error)
    except Exception:  # noqa: BLE001 - whatever `__str__` raises; `error` itself is shown
        message = repr(error.args)
    replacement = RedactedError(f"{type(error).__name__}: {redactor.redact_text(message).strip()}")
    for note in getattr(error, "__notes__", None) or ():
        replacement.add_note(redactor.redact_text(str(note)))
    return replacement.with_traceback(error.__traceback__)


def _redact_in_place(error: BaseException, redactor: Redactor, seen: set[int]) -> None:
    if id(error) in seen:
        return
    seen.add(id(error))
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
    if isinstance(error, BaseExceptionGroup):
        for inner in error.exceptions:
            _redact_in_place(inner, redactor, seen)
    for linked in (error.__cause__, error.__context__):
        if linked is None:
            continue
        _redact_in_place(linked, redactor, seen)
        shown = _shown(linked)
        if redactor.redact_text(shown) != shown:
            # A chained exception that still shows a secret is dropped, not shown.
            error.__cause__ = None
            error.__suppress_context__ = True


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


def process_redactor() -> Redactor:
    """The single `Redactor` for this process."""
    return _process_redactor


def configure_redactor(config: Config) -> Redactor:
    """Build and install the process `Redactor` from `config` and return it."""
    global _process_redactor
    redactor = Redactor.from_config(config)
    with _process_lock:
        _process_redactor = redactor
    install_logging_redaction()
    return redactor


def sync_redactor(config: Config) -> Redactor:
    """Add `config`'s secrets to the process `Redactor` and return it."""
    redactor = _process_redactor
    redactor.add_config(config)
    install_logging_redaction()
    return redactor


def register_secret(key: str, value: str) -> None:
    """Register a secret resolved during the process (such as from the OS keychain)."""
    install_logging_redaction()
    _process_redactor.add(key, value)


def reset_redactor() -> None:
    """Reset the process `Redactor` to an empty one (for test isolation)."""
    global _process_redactor
    with _process_lock:
        _process_redactor = Redactor()
