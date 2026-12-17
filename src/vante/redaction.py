"""Redact configured and keychain secrets before storage or output (ADR-0014).

Every secret value of at least `MIN_SECRET_LENGTH` characters is replaced with
``[REDACTED:<config path>]``, matching longest values first in a single pass.
This module is framework-free (ADR-0005) so the store, runner, logging and future
LangGraph checkpoint serializer can all share one `Redactor`.
"""

import logging
import re
import threading
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, override
from urllib.parse import quote, unquote

import keyring
import keyring.errors
from pydantic import AnyUrl, BaseModel, JsonValue, SecretStr

from vante.config import KEYRING_SERVICE, KNOWN_PROVIDERS, Config, load_config

MIN_SECRET_LENGTH = 8
"""Secrets shorter than this aren't redacted, so ordinary text isn't mangled (ADR-0014)."""


@dataclass(frozen=True, slots=True)
class _Compiled:
    pattern: re.Pattern[str] | None
    replacements: Mapping[str, str]
    byte_pattern: re.Pattern[bytes] | None = None
    byte_replacements: Mapping[bytes, bytes] | None = None
    overlap: int = 0


_EMPTY = _Compiled(pattern=None, replacements={})


class Redactor:
    """Replaces configured secret values with ``[REDACTED:<config path>]``."""

    def __init__(self, secrets: Mapping[str, str] | None = None) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, str] = {}
        self._compiled: _Compiled = _EMPTY
        if secrets is not None:
            for path, value in secrets.items():
                self._record(path, value)
            self._recompile()

    @classmethod
    def from_config(
        cls,
        config: Config,
        *,
        keychain: bool = True,
        key_names: Iterable[str] = (),
    ) -> "Redactor":
        """Build a `Redactor` from `config`'s secret fields, URL passwords and keychain keys."""
        redactor = cls()
        redactor.add_config(config, keychain=keychain, key_names=key_names)
        return redactor

    @property
    def is_empty(self) -> bool:
        """Whether this redactor has no secrets to redact."""
        return self._compiled.pattern is None

    def add(self, path: str, value: str) -> None:
        """Register a secret under `path`. Ignore values under 8 characters."""
        if len(value) < MIN_SECRET_LENGTH:
            return
        with self._lock:
            if self._record(path, value):
                self._recompile()

    def add_config(
        self,
        config: Config,
        *,
        keychain: bool = True,
        key_names: Iterable[str] = (),
    ) -> None:
        """Merge secrets from `config` and optional keychain accounts."""
        items: list[tuple[str, str]] = list(_config_secrets(config))
        if keychain:
            items.extend(_keychain_secrets(config, key_names))
        with self._lock:
            changed = False
            for path, value in items:
                changed = self._record(path, value) or changed
            if changed:
                self._recompile()

    def redact_text(self, text: str) -> str:
        """Return `text` with every registered secret replaced by ``[REDACTED:<config path>]``."""
        compiled = self._compiled
        if compiled.pattern is None or not text:
            return text
        replacements = compiled.replacements
        return compiled.pattern.sub(lambda match: replacements[match.group(0)], text)

    def redact_bytes(self, data: bytes) -> bytes:
        """Replace exact UTF-8 secret sequences even in otherwise binary data."""
        compiled = self._compiled
        replacements = compiled.byte_replacements
        if compiled.byte_pattern is None or replacements is None:
            return data
        return compiled.byte_pattern.sub(lambda m: replacements[m[0]], data)

    def redact_chunks(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """Keep enough undecided bytes for the longest secret spanning a chunk boundary."""
        compiled = self._compiled
        pattern, replacements = compiled.byte_pattern, compiled.byte_replacements
        if pattern is None or replacements is None:
            yield from chunks
            return
        pending = b""
        for chunk in chunks:
            data = pending + chunk
            cutoff = max(0, len(data) - compiled.overlap)
            # Finish any match starting before the cutoff, even if it ends beyond it.
            start = 0
            out = bytearray()
            for match in pattern.finditer(data):
                if match.start() >= cutoff:
                    break
                out.extend(data[start : match.start()])
                out.extend(replacements[match[0]])
                start = match.end()
            out.extend(data[start:cutoff])
            pending = data[max(start, cutoff) :]
            if out:
                yield bytes(out)
        if pending:
            yield pattern.sub(lambda m: replacements[m[0]], pending)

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
        changed = self._record_literal(path, value)
        encoded = quote(value, safe="")
        if encoded != value:
            changed = self._record_literal(path, encoded) or changed
        return changed

    def _record_literal(self, path: str, literal: str) -> bool:
        existing = self._entries.get(literal)
        if existing is not None and existing <= path:
            return False
        self._entries[literal] = path
        return True

    def _recompile(self) -> None:
        if not self._entries:
            self._compiled = _EMPTY
            return
        ordered = sorted(self._entries.items(), key=lambda item: (-len(item[0]), item[1]))
        pattern = re.compile("|".join(re.escape(value) for value, _ in ordered))
        replacements = {value: f"[REDACTED:{path}]" for value, path in ordered}
        encoded = {k.encode(): v.encode() for k, v in replacements.items()}
        self._compiled = _Compiled(
            pattern,
            replacements,
            re.compile(b"|".join(map(re.escape, encoded))),
            encoded,
            max(map(len, encoded)) - 1,
        )


def _config_secrets(value: object, path: tuple[str, ...] = ()) -> Iterator[tuple[str, str]]:
    """Yield `(config_path, secret_value)` for every `SecretStr` and URL password in `value`."""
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


def _keychain_secrets(config: Config, key_names: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Yield `(config_path, secret_value)` from the OS keychain for unset provider/adapter keys."""
    accounts: list[str] = []
    for provider in KNOWN_PROVIDERS:
        if config.providers.anthropic.api_key is None:
            accounts.append(f"providers.{provider}.api_key")
    for name in key_names:
        if name not in config.keys:
            accounts.append(f"keys.{name}")
    for account in accounts:
        value = _read_keychain(account)
        if value is not None:
            yield account, value


def _read_keychain(account: str) -> str | None:
    try:
        secret = keyring.get_password(KEYRING_SERVICE, account)
    except keyring.errors.KeyringError:
        return None
    if secret is None or not secret.strip():
        return None
    return secret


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
    message = record.getMessage()
    safe = redactor.redact_text(message)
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
    """Install process-wide logging redaction (idempotent).

    Wraps the stdlib `LogRecord` factory once so records emitted on any logger — including child
    loggers, third-party libraries and handlers added later — are redacted before any handler
    formats them, and attaches `RedactingFilter` to root handlers for any extra attributes.
    """
    global _logging_installed
    with _process_lock:
        if not _logging_installed:
            previous_factory = logging.getLogRecordFactory()

            def _redacting_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
                record = previous_factory(*args, **kwargs)
                # httpx must scrub URL objects before formatting loses the query boundary.
                # Its logger runs our filter immediately afterwards (see egress).
                if record.name != "httpx" or not any(
                    isinstance(f, RedactingFilter) for f in logging.getLogger("httpx").filters
                ):
                    _redact_log_record(record, _process_redactor)
                if not _process_redactor.is_empty:
                    record.__dict__ = _LogFields(record.__dict__)
                return record

            logging.setLogRecordFactory(_redacting_record_factory)
            _logging_installed = True
        root = logging.getLogger()
        if _root_filter not in root.filters:
            root.addFilter(_root_filter)
        for handler in root.handlers:
            if _root_filter not in handler.filters:
                handler.addFilter(_root_filter)


def process_redactor() -> Redactor:
    """The single `Redactor` for this process."""
    return _process_redactor


def configure_redactor(
    config: Config,
    *,
    keychain: bool = True,
    key_names: Iterable[str] = (),
) -> Redactor:
    """Build and install the process `Redactor` from `config` and return it."""
    global _process_redactor
    redactor = Redactor.from_config(config, keychain=keychain, key_names=key_names)
    with _process_lock:
        _process_redactor = redactor
    install_logging_redaction()
    return redactor


def sync_redactor(
    config: Config,
    *,
    keychain: bool = True,
    key_names: Iterable[str] = (),
) -> Redactor:
    """Add `config`'s secrets (and any keychain `key_names`) to the process `Redactor`."""
    redactor = _process_redactor
    redactor.add_config(config, keychain=keychain, key_names=key_names)
    install_logging_redaction()
    return redactor


def register_secret(path: str, value: str) -> None:
    """Register a secret resolved during the process (such as from the OS keychain)."""
    install_logging_redaction()
    _process_redactor.add(path, value)


def apply_process_redaction(env: Mapping[str, str] | None = None) -> Redactor:
    """Build the process `Redactor` once from the global config and ``VANTE_*`` environment.

    Called at CLI process start. Because project and investigation configs can't hold secrets
    (ADR-0014), the global config plus ``VANTE_*`` plus the OS keychain covers every secret.
    Refuse to start the command if global settings cannot be validated.
    """
    install_logging_redaction()
    config = load_config(env=env)
    return configure_redactor(config)


def reset_redactor() -> None:
    """Reset the process `Redactor` to an empty one (for test isolation)."""
    global _process_redactor
    with _process_lock:
        _process_redactor = Redactor()
