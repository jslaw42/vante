"""`Redactor`: the secrets to redact, and redaction of text, bytes, streams and structures."""

import threading
from collections.abc import Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import unquote

from pydantic import AnyUrl, BaseModel, JsonValue, SecretStr

from vante.config import Config
from vante.redaction._matching import Matchers, StreamRedactor, compile_matchers

MIN_SECRET_LENGTH = 8
"""Secrets shorter than this aren't redacted, so ordinary text isn't mangled (ADR-0014)."""


class Redactor:
    """Replaces configured secret values with ``[REDACTED:<config key>]``."""

    def __init__(self, secrets: Mapping[str, str] | None = None) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, str] = {}  # config key by value
        # Replaced together, so a reader never sees one without the other's secrets.
        self._matchers: Matchers | None = None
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
        return self._matchers is None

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
        matchers = self._matchers
        return text if matchers is None or not text else matchers.text.redact(text)

    def redact_bytes(self, data: bytes) -> bytes:
        """Replace exact UTF-8 secret sequences even in otherwise binary data."""
        matchers = self._matchers
        return data if matchers is None else matchers.data.redact(data)

    def text_stream(self) -> StreamRedactor[str]:
        """Create an incremental text redactor for streaming text chunks."""
        matchers = self._matchers
        return StreamRedactor(None if matchers is None else matchers.text, "")

    def redact_text_chunks(self, chunks: Iterable[str]) -> Iterator[str]:
        """Redact a stream of text, also where a secret spans a chunk boundary."""
        yield from _redact_stream(self.text_stream(), chunks)

    def redact_chunks(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """Redact a stream of bytes, also where a secret spans a chunk boundary."""
        matchers = self._matchers
        if matchers is None:
            yield from chunks
        else:
            yield from _redact_stream(StreamRedactor(matchers.data, b""), chunks)

    def redact_json(self, value: JsonValue) -> JsonValue:
        """Recursively redact every string (keys and values) in a JSON value."""
        if self.is_empty:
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
        if self.is_empty:
            return dict(attributes)
        return {self.redact_text(k): self.redact_json(v) for k, v in attributes.items()}

    def redact_value(self, value: Any) -> Any:
        """Prepare structured fields for logging without retaining arbitrary objects.

        Never raises an `Exception`: what can't be read or shown becomes a placeholder.
        """
        if self.is_empty:
            return value
        try:
            return self._redact_value(value)
        except Exception:  # noqa: BLE001 - its text may hold a secret, so it isn't logged
            # A container that holds itself, or that fails while it is read.
            return self.redact_text(unprintable_placeholder(value))

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, bytes):
            return self.redact_bytes(value)
        if value is None or type(value) in (bool, int, float):
            return value
        if isinstance(value, dict):
            return {self._redact_value(k): self._redact_value(v) for k, v in value.items()}
        for kind in (list, tuple, set, frozenset):
            if isinstance(value, kind):
                return kind(self._redact_value(item) for item in value)
        # A handler may use either str or repr, including inside a container.
        # Retain only the redacted display text for other objects.
        return self.redact_text(display_text(value))

    def _record(self, path: str, value: str) -> bool:
        if len(value) < MIN_SECRET_LENGTH:
            return False
        existing = self._entries.get(value)
        if existing is not None and existing <= path:
            return False
        self._entries[value] = path
        return True

    def _recompile(self) -> None:
        if self._entries:
            self._matchers = compile_matchers(self._entries)


def display_text(value: object) -> str:
    """``str(value)``, or a placeholder naming its type if that raises."""
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - its text may hold a secret, so it isn't logged
        return unprintable_placeholder(value)


def unprintable_placeholder(value: object) -> str:
    """What to show for an object that can't be converted to text."""
    return f"<unprintable {type(value).__name__} object>"


def _redact_stream[T: (str, bytes)](stream: StreamRedactor[T], chunks: Iterable[T]) -> Iterator[T]:
    for chunk in chunks:
        if safe := stream.feed(chunk):
            yield safe
    if tail := stream.flush():
        yield tail


def _config_secrets(value: object, path: tuple[str, ...] = ()) -> Iterator[tuple[str, str]]:
    """Yield `(config_key, secret_value)` for every `SecretStr` and URL password in `value`."""
    if isinstance(value, SecretStr):
        yield ".".join(path), value.get_secret_value()
    elif isinstance(value, AnyUrl):
        yield from _url_passwords(value, ".".join(path))
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _config_secrets(getattr(value, name), (*path, name))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _config_secrets(item, (*path, str(key)))


def _url_passwords(url: AnyUrl, key: str) -> Iterator[tuple[str, str]]:
    if url.password is None:
        return
    decoded = unquote(url.password)
    # Check the decoded password's length so short passwords like `s@cret`
    # aren't turned into an 8-char secret merely by percent-encoding.
    if len(decoded) >= MIN_SECRET_LENGTH:
        yield key, decoded
        if url.password != decoded:
            yield key, url.password
