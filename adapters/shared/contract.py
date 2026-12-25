"""vante's adapter contract from a wrapper's side: the input on stdin, the records on stdout.

Nothing here is about one tool, so any wrapper can use it (ADR-0002, ADR-0016, ADR-0020).
"""

import hashlib
import json
import math
import os
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TextIO

ARTIFACTS = Path("/artifacts")
"""The run directory as the container sees it."""
TMP = Path("/tmp")  # noqa: S108 - the container's own tmpfs
"""The only other directory a wrapper can write to."""

type Record = dict[str, object]


class WrapperError(Exception):
    """The adapter run failed. `run_main()` reports it on stderr and exits non-zero."""


class SubjectFailed(Exception):
    """One subject can't be done. The message says why; it never carries proxy credentials."""


@dataclass(frozen=True)
class Container:
    """What vante gives the container a wrapper runs in (ADR-0020). Tests pass their own."""

    stdin: TextIO
    """The `AdapterInput`."""
    stdout: TextIO
    """Where the contract records go, as JSONL."""
    env: Mapping[str, str]
    artifacts: Path
    """The run directory."""
    tmp: Path

    @classmethod
    def current(cls) -> "Container":
        """The one this process runs in."""
        return cls(sys.stdin, sys.stdout, os.environ, ARTIFACTS, TMP)


@dataclass(frozen=True)
class InputEntity:
    """One input entity, with vante's ID for it."""

    id: str
    type: str
    value: str


@dataclass(frozen=True)
class AdapterInput:
    """What vante sends on stdin, its structure checked."""

    entities: tuple[InputEntity, ...]
    settings: Mapping[str, object]
    subject_hosts: tuple[str, ...] | None
    """The project's subject hosts, which only a passive run gets (contract 1.2, ADR-0033)."""

    def require_type(self, entity_type: str, refusal: str) -> None:
        """Fail the run for an input of another type. `refusal` reads like `x takes URLs`."""
        for entity in self.entities:
            if entity.type != entity_type:
                raise WrapperError(f"{refusal}, not {entity.type}")


def read_input(stdin: TextIO, contract_version: str) -> AdapterInput:
    """The `AdapterInput` on `stdin`, for a wrapper that speaks `contract_version`."""
    try:
        data = json.load(stdin)
    except ValueError as error:
        raise WrapperError(f"stdin is not an AdapterInput: {error}") from None
    version = data.get("contract_version") if isinstance(data, dict) else None
    entities = data.get("inputs") if isinstance(data, dict) else None
    settings = data.get("settings", {}) if isinstance(data, dict) else None
    hosts = data.get("subject_hosts") if isinstance(data, dict) else None
    if (
        not isinstance(version, str)
        or not isinstance(entities, list)
        or not isinstance(settings, dict)
        or not all(_is_input_entity(entity) for entity in entities)
        or not (
            hosts is None or (isinstance(hosts, list) and all(isinstance(h, str) for h in hosts))
        )
    ):
        raise WrapperError("stdin is not an AdapterInput")
    if version.partition(".")[0] != contract_version.partition(".")[0]:
        raise WrapperError(
            f"contract version {version} isn't supported; this wrapper speaks {contract_version}"
        )
    return AdapterInput(
        entities=tuple(InputEntity(e["id"], e["type"], e["value"]) for e in entities),
        settings=settings,
        subject_hosts=None if hosts is None else tuple(hosts),
    )


def _is_input_entity(entity: object) -> bool:
    return isinstance(entity, dict) and all(
        isinstance(entity.get(key), str) for key in ("id", "type", "value")
    )


def parse_timeout(settings: Mapping[str, object], default: float) -> float:
    """The run's time budget: `settings.timeout_seconds`, or `default` without one."""
    if "timeout_seconds" not in settings:
        return default
    raw = settings["timeout_seconds"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise WrapperError("settings.timeout_seconds must be a positive number")
    try:
        value = float(raw)
    except OverflowError:
        raise WrapperError("settings.timeout_seconds must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise WrapperError("settings.timeout_seconds must be a positive number")
    return value


def adapter_version(env: Mapping[str, str]) -> str:
    """The wrapped tool's version, which the image sets as `ADAPTER_VERSION`."""
    version = env.get("ADAPTER_VERSION", "")
    if not version:
        raise WrapperError("ADAPTER_VERSION isn't set")
    return version


def read_replay(env: Mapping[str, str]) -> bytes | None:
    """The recorded tool output `ADAPTER_REPLAY` names, or `None` when the tool must run."""
    path = env.get("ADAPTER_REPLAY")
    if path is None:
        return None
    try:
        return Path(path).read_bytes()
    except OSError as error:
        raise WrapperError(f"could not read ADAPTER_REPLAY {path!r}: {error}") from None


@dataclass(frozen=True)
class Artifact:
    """A file for `/artifacts`, and the record that declares it."""

    path: str
    media_type: str
    content: bytes

    def record(self) -> Record:
        return {
            "kind": "artifact",
            "sha256": sha256(self.content),
            "path": self.path,
            "media_type": self.media_type,
        }


def outcome(subject: str, status: Literal["failed", "rate_limited"]) -> Record:
    """The outcome record of a subject that wasn't done."""
    return {"kind": "outcome", "subject": subject, "status": status}


def write_artifacts(directory: Path, files: Iterable[Artifact]) -> None:
    for file in files:
        try:
            (directory / file.path).write_bytes(file.content)
        except OSError as error:
            raise WrapperError(f"could not write {file.path} to /artifacts: {error}") from None


def write_records(
    stdout: TextIO,
    records: Iterable[Record],
    *,
    name: str,
    version: str,
    contract_version: str,
) -> None:
    """Write the header and then `records` as JSONL."""
    header: Record = {
        "kind": "header",
        "contract_version": contract_version,
        "adapter": {"name": name, "version": version},
    }
    for record in [header, *records]:
        stdout.write(json.dumps(record, separators=(",", ":")) + "\n")


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def note(name: str, message: str) -> None:
    """A line on stderr, which vante keeps as an artifact."""
    print(f"{name} adapter: {message}", file=sys.stderr)


def run_main(name: str, run: Callable[[], None]) -> int:
    """The entrypoint's exit status: 0, or 1 with a note when `run` raises `WrapperError`."""
    try:
        run()
    except WrapperError as error:
        note(name, str(error))
        return 1
    return 0
