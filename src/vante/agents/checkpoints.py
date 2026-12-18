"""LangGraph's SQLite checkpointer on `<project>/checkpoints.db` (ADR-0004, ADR-0005, ADR-0014).

Every checkpoint, pending write and metadata payload passes through `vante.redaction`'s
`Redactor` before bytes reach disk, so configured secrets never land in `checkpoints.db`
while serialized LangChain messages and graph state round-trip cleanly.
"""

import copy
import json
from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast, override

import aiosqlite
import ormsgpack
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    SerializerProtocol,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from vante.project import CHECKPOINTS_NAME, ProjectError
from vante.redaction import Redactor, process_redactor
from vante.store._db import BUSY_TIMEOUT_SECONDS

_MSGPACK_PACK_OPTIONS = ormsgpack.OPT_NON_STR_KEYS | ormsgpack.OPT_REPLACE_SURROGATES
_ROUTING_CONFIG_KEYS = frozenset({"thread_id", "checkpoint_ns", "checkpoint_id"})


class RedactingSerializer:
    """`SerializerProtocol` wrapper that redacts configured secrets before bytes hit disk.

    Wraps `JsonPlusSerializer` by default so LangGraph checkpoints, pending writes and
    nested LangChain messages remain valid msgpack and round-trip cleanly with
    ``[REDACTED:<config key>]`` placeholders (ADR-0014).
    """

    def __init__(
        self,
        inner: SerializerProtocol | None = None,
        *,
        redactor: Redactor | None = None,
    ) -> None:
        self._inner: SerializerProtocol = inner if inner is not None else JsonPlusSerializer()
        self._redactor = redactor

    def _active_redactor(self) -> Redactor:
        return self._redactor if self._redactor is not None else process_redactor()

    def with_msgpack_allowlist(
        self, extra_allowlist: Collection[tuple[str, ...]]
    ) -> "RedactingSerializer":
        """Return a clone whose inner `JsonPlusSerializer` carries the merged allowlist."""
        if not isinstance(self._inner, JsonPlusSerializer):
            return self
        updated = self._inner.with_msgpack_allowlist(extra_allowlist)
        if updated is self._inner:
            return self
        return RedactingSerializer(updated, redactor=self._redactor)

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        type_, data = self._inner.dumps_typed(obj)
        redactor = self._active_redactor()
        if redactor.is_empty or type_ == "null":
            return type_, data
        if type_ in ("bytes", "bytearray"):
            return type_, redactor.redact_bytes(data)
        if type_ == "msgpack":
            return type_, _redact_msgpack(data, redactor)
        if type_ == "json":
            return type_, _redact_json_bytes(data, redactor)
        raise TypeError(f"RedactingSerializer cannot safely redact checkpoint encoding {type_!r}")

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        return self._inner.loads_typed(data)


def _redact_msgpack(data: bytes, redactor: Redactor) -> bytes:
    """Unpack a msgpack payload without reviving custom types, redact strings/bytes, re-pack."""
    unpacked = ormsgpack.unpackb(
        data,
        ext_hook=lambda code, ext_bytes: _redact_msgpack_ext(code, ext_bytes, redactor),
        option=ormsgpack.OPT_NON_STR_KEYS,
    )
    redacted = _redact_msgpack_value(unpacked, redactor)
    return ormsgpack.packb(redacted, option=_MSGPACK_PACK_OPTIONS)


def _redact_msgpack_ext(code: int, ext_bytes: bytes, redactor: Redactor) -> ormsgpack.Ext:
    """Redact inside LangGraph's nested msgpack Ext payloads while preserving their type tags."""
    try:
        inner = ormsgpack.unpackb(
            ext_bytes,
            ext_hook=lambda c, b: _redact_msgpack_ext(c, b, redactor),
            option=ormsgpack.OPT_NON_STR_KEYS,
        )
    except ormsgpack.MsgpackDecodeError:
        return ormsgpack.Ext(code, redactor.redact_bytes(ext_bytes))
    redacted = _redact_msgpack_value(inner, redactor)
    return ormsgpack.Ext(code, ormsgpack.packb(redacted, option=_MSGPACK_PACK_OPTIONS))


def _redact_msgpack_value(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact_text(value)
    if isinstance(value, bytes):
        return redactor.redact_bytes(value)
    if isinstance(value, list):
        return [_redact_msgpack_value(item, redactor) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_msgpack_value(item, redactor) for item in value)
    if isinstance(value, dict):
        return {
            _redact_msgpack_value(k, redactor): _redact_msgpack_value(v, redactor)
            for k, v in value.items()
        }
    return value


def _redact_json_bytes(data: bytes, redactor: Redactor) -> bytes:
    parsed = json.loads(data.decode("utf-8"))
    redacted = _redact_metadata_value(parsed, redactor)
    return json.dumps(redacted, ensure_ascii=False).encode("utf-8")


def _redact_metadata_value(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact_text(value)
    if isinstance(value, list):
        return [_redact_metadata_value(item, redactor) for item in value]
    if isinstance(value, tuple):
        return [_redact_metadata_value(item, redactor) for item in value]
    if isinstance(value, dict):
        return {
            (redactor.redact_text(k) if isinstance(k, str) else k): _redact_metadata_value(
                v, redactor
            )
            for k, v in value.items()
        }
    return value


def _redact_put_metadata(
    config: RunnableConfig,
    metadata: CheckpointMetadata,
    redactor: Redactor,
) -> tuple[RunnableConfig, CheckpointMetadata]:
    """Redact checkpoint metadata and config metadata copied by `AsyncSqliteSaver.aput`."""
    safe_metadata = cast(CheckpointMetadata, _redact_metadata_value(dict(metadata), redactor))
    safe_config = cast(RunnableConfig, dict(config))
    if (cfg_meta := config.get("metadata")) is not None:
        safe_config["metadata"] = _redact_metadata_value(dict(cfg_meta), redactor)
    if (configurable := config.get("configurable")) is not None:
        safe_configurable: dict[str, Any] = {}
        for key, value in configurable.items():
            if key in _ROUTING_CONFIG_KEYS:
                safe_configurable[key] = value
            else:
                safe_configurable[redactor.redact_text(key)] = _redact_metadata_value(
                    value, redactor
                )
        safe_config["configurable"] = safe_configurable
    return safe_config, safe_metadata


class _RedactingSqliteSaver(AsyncSqliteSaver):
    """`AsyncSqliteSaver` with secret redaction for both serialized state and JSON metadata."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        redactor: Redactor | None = None,
        serde: SerializerProtocol | None = None,
    ) -> None:
        self._redactor = redactor
        super().__init__(
            conn,
            serde=serde if serde is not None else RedactingSerializer(redactor=redactor),
        )

    @override
    def with_allowlist(
        self, extra_allowlist: Collection[tuple[str, ...]]
    ) -> "_RedactingSqliteSaver":
        if isinstance(self.serde, RedactingSerializer):
            updated = self.serde.with_msgpack_allowlist(extra_allowlist)
            if updated is self.serde:
                return self
            clone = copy.copy(self)
            clone.serde = updated
            return clone
        return cast("_RedactingSqliteSaver", super().with_allowlist(extra_allowlist))

    @override
    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        redactor = self._redactor if self._redactor is not None else process_redactor()
        if not redactor.is_empty:
            config, metadata = _redact_put_metadata(config, metadata, redactor)
        return await super().aput(config, checkpoint, metadata, new_versions)


@asynccontextmanager
async def open_checkpointer(
    project: Path,
    *,
    redactor: Redactor | None = None,
) -> AsyncGenerator[AsyncSqliteSaver]:
    """Open LangGraph's SQLite checkpointer on `<project>/checkpoints.db` (ADR-0004, ADR-0005).

    Creates `checkpoints.db` fresh if it is missing or was deleted; a missing file is never
    an error and never loses findings in `vante.db`. Every checkpoint, pending write and
    metadata entry is redacted with `redactor` (defaulting to `process_redactor()`) before
    hitting disk (ADR-0014).
    """
    if not project.is_dir():
        raise ProjectError(f"not a project directory: {project}")
    path = project / CHECKPOINTS_NAME
    async with aiosqlite.connect(str(path), timeout=BUSY_TIMEOUT_SECONDS) as conn:
        saver = _RedactingSqliteSaver(conn, redactor=redactor)
        await saver.setup()
        yield saver
