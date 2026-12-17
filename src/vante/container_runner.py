"""The container runner: one container adapter run as a hardened `docker run` (ADR-0020).

`container_run` starts the adapter's pinned image with the fixed hardening flags, writes the
run's `AdapterInput` to stdin, and reads the contract records from stdout. What it yields is
everything ingest needs: the records, the run directory the container wrote its captures to,
the recorded command, and stderr. The run directory is removed when the `async with` ends,
after ingest, whether the run succeeded or not.

vante talks to the container runtime only through the `container.cli` binary (ADR-0013), and
only through the `ContainerCli` seam: `DockerCli` is the real one, and tests use a fake that
replays a canned run, so pytest never runs Docker. Argv never goes through a shell.

A run fails with `AdapterRunError`, and nothing of it may be ingested, when the container
outlasts its timeout (it is killed first), exits non-zero, writes more than `STDOUT_CAP`
bytes to stdout, or writes a line that isn't a contract record. A cancelled run kills its
container too, then lets the cancellation through.
"""

import asyncio
import contextlib
import csv
import io
import os
import secrets
import shlex
import shutil
import stat
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from vante.adapters.base import (
    AdapterManifest,
    AdapterRunError,
    InputEntity,
    Resources,
    RunnerError,
)
from vante.adapters.images import PinnedImage
from vante.config import Config
from vante.schema import AdapterInput, ContractRecord, parse_record
from vante.store.artifacts import DIRECTORY_NAME as ARTIFACTS_DIR

STDOUT_CAP = 64 * 2**20
"""How much a container adapter may write to stdout: 64 MiB."""

STDERR_CAP = 64 * 2**20
"""How much of a container adapter's stderr is kept as an artifact; the rest is dropped."""

STDERR_TAIL_LINES = 20
"""How many of stderr's last lines a failed run's error shows."""

RUNS_DIR = Path(ARTIFACTS_DIR) / ".runs"
"""Where run directories are made, relative to the project."""

_CHUNK = 2**16
_STDERR_TAIL_BYTES = 2**16
_KILL_RETRY_INTERVAL = 0.25
_KILL_DEADLINE = 10.0
_ARTIFACTS_PLACEHOLDER = "<artifacts>"
_USER_PLACEHOLDER = "<uid>:<gid>"
_NETWORK_PLACEHOLDER = "<egress-network>"
_DIRECT_NETWORK = "bridge"
_CLEARED_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
"""Proxy variables explicitly cleared via `-e VAR=` on every container run so Docker/Podman
client proxy config (`~/.docker/config.json`) cannot inject a proxy into a direct run."""
_DOCKER_ERROR = 125
"""The exit status `docker run` and `podman run` use when the container didn't start."""


class ContainerProcess(Protocol):
    """A running `docker run`: its output streams and its exit status."""

    @property
    def stdout(self) -> asyncio.StreamReader: ...

    @property
    def stderr(self) -> asyncio.StreamReader: ...

    async def wait(self) -> int:
        """Wait for the container CLI to exit and return its exit status."""
        ...


class ContainerCli(Protocol):
    """The container CLI, as the container runner uses it: run, kill and image inspection."""

    async def run(self, args: Sequence[str], *, stdin: bytes) -> ContainerProcess:
        """Start the CLI with `args` (`run …`), and write `stdin` to it, then close it."""
        ...

    async def kill(self, name: str) -> None:
        """Kill the container called `name`. A container that is already gone is no error."""
        ...

    async def has_image(self, reference: str) -> bool:
        """Whether the image `reference` is present locally, without pulling it."""
        ...


@dataclass(frozen=True, kw_only=True)
class Limits:
    """The limits a container adapter run gets: the manifest's, overridden by config."""

    resources: Resources
    timeout: timedelta


def effective_limits(manifest: AdapterManifest, config: Config) -> Limits:
    """The manifest's resources and timeout, each overridden by `[adapters.<name>.limits]`."""
    if manifest.resources is None:
        raise ValueError(f"{manifest.name} isn't a container adapter")
    settings = config.adapters.get(manifest.name)
    if settings is None:
        return Limits(resources=manifest.resources, timeout=manifest.timeout)
    overrides = settings.limits.model_dump(exclude_none=True)
    timeout = overrides.pop("timeout", manifest.timeout)
    return Limits(resources=replace(manifest.resources, **overrides), timeout=timeout)


@dataclass(frozen=True, kw_only=True)
class ContainerRun:
    """What one container adapter run returned, for ingest."""

    records: tuple[ContractRecord, ...]
    run_dir: Path
    """The host side of `/artifacts`, where the run wrote its captures."""
    command: str
    """The `docker run` command line, with the run directory, the UID and GID and the
    network replaced by placeholders (ADR-0020)."""
    image_digest: str
    stderr: bytes
    exit_status: int
    started_at: datetime
    ended_at: datetime


@contextlib.asynccontextmanager
async def container_run(
    cli: ContainerCli,
    config: Config,
    manifest: AdapterManifest,
    inputs: Sequence[InputEntity],
    *,
    project: Path,
) -> AsyncGenerator[ContainerRun]:
    """Run the container adapter `manifest` over `inputs`; remove the run directory after.

    Raises `RunnerError` before anything starts when the run would be as root or the image
    isn't present locally, and `AdapterRunError` when the run fails.
    """
    image = manifest.image
    if image is None:
        raise ValueError(f"{manifest.name} isn't a container adapter")
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        raise RunnerError(
            f"vante won't run the {manifest.name} container as root (UID 0); "
            "run vante as your own user"
        )
    if not await cli.has_image(image.by_digest):
        raise RunnerError(
            f"the {manifest.name} image isn't present locally; "
            f"run `vante tools pull {manifest.name}`"
        )
    token = secrets.token_hex(8)
    run_dir = project.resolve() / RUNS_DIR / token
    run_dir.mkdir(parents=True, mode=0o700)
    try:
        flags = _Flags(
            cli=config.container.cli,
            token=token,
            run_dir=run_dir,
            user=f"{uid}:{gid}",
            network=_DIRECT_NETWORK,
            limits=effective_limits(manifest, config),
            extra_args=config.container.extra_args,
            image=image,
        )
        stdin = AdapterInput(
            inputs=tuple(inputs),
            settings={"timeout_seconds": _timeout_budget(flags.limits.timeout)},
        )
        yield await _run(cli, flags, manifest, stdin.model_dump_json().encode())
    finally:
        await asyncio.to_thread(_remove, run_dir)


def _timeout_budget(timeout: timedelta) -> int:
    """The seconds the wrapper has to finish cleanly before `docker kill` fires."""
    timeout_s = int(timeout.total_seconds())
    return max(1, timeout_s - min(60, timeout_s // 10))


@dataclass(frozen=True, kw_only=True)
class _Flags:
    """Everything the `docker run` argv is built from."""

    cli: str
    token: str
    run_dir: Path
    user: str
    network: str
    limits: Limits
    extra_args: Sequence[str]
    image: PinnedImage

    @property
    def name(self) -> str:
        return f"vante-{self.token}"

    def args(self) -> list[str]:
        """The argv after the CLI binary: exactly ADR-0020's flags, then the extra args."""
        return self._args(run_dir=str(self.run_dir), user=self.user, network=self.network)

    def command(self) -> str:
        """The command line for the evidence, with the analyst's paths and IDs left out."""
        args = self._args(
            run_dir=_ARTIFACTS_PLACEHOLDER, user=_USER_PLACEHOLDER, network=_NETWORK_PLACEHOLDER
        )
        return shlex.join([Path(self.cli).name, *args])

    def _args(self, *, run_dir: str, user: str, network: str) -> list[str]:
        resources = self.limits.resources
        args = [
            "run",
            "--rm",
            "-i",
            "--pull",
            "never",
            "--name",
            self.name,
            "--label",
            f"vante.run={self.token}",
            "--read-only",
            "--tmpfs",
            # The container's own /tmp, on a tmpfs: not the host's temp directory.
            f"/tmp:rw,nosuid,nodev,size={resources.tmpfs_size}",  # noqa: S108
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            user,
        ]
        if Path(self.cli).name == "podman":
            args.append("--userns=keep-id")
        args += [
            "--pids-limit",
            str(resources.pids),
            "--memory",
            str(resources.memory),
            "--cpus",
            f"{resources.cpus:g}",
            "--mount",
            _csv(["type=bind", f"src={run_dir}", "dst=/artifacts"]),
            "--network",
            network,
            *(arg for var in _CLEARED_PROXY_VARS for arg in ("-e", f"{var}=")),
            *self.extra_args,
            self.image.by_digest,
        ]
        return args


def _csv(fields: list[str]) -> str:
    """`--mount`'s value: CSV, so a path with a comma or a quote stays one field."""
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(fields)
    return out.getvalue()


async def _run(
    cli: ContainerCli, flags: _Flags, manifest: AdapterManifest, stdin: bytes
) -> ContainerRun:
    seconds = flags.limits.timeout.total_seconds()
    started_at = datetime.now(UTC)
    process = await cli.run(flags.args(), stdin=stdin)
    records: list[ContractRecord] = []
    stderr = _Stderr()
    reading_stderr = asyncio.create_task(stderr.read(process.stderr))
    finished = False
    try:
        async with asyncio.timeout(seconds):
            unterminated = await _records(process.stdout, manifest, records)
            await asyncio.shield(reading_stderr)
            exit_status = await process.wait()
        finished = True
    except TimeoutError:
        raise AdapterRunError(
            f"the {manifest.name} adapter run timed out after {seconds:g} s"
        ) from None
    finally:
        if not finished:
            await asyncio.shield(_kill(cli, flags.name, process, reading_stderr))
    ended_at = datetime.now(UTC)
    if exit_status != 0:
        raise AdapterRunError(_failure(manifest, flags, exit_status, stderr.tail()))
    if unterminated:
        records.append(_parse(unterminated, len(records) + 1, manifest))
    return ContainerRun(
        records=tuple(records),
        run_dir=flags.run_dir,
        command=flags.command(),
        image_digest=flags.image.digest,
        stderr=stderr.head(),
        exit_status=exit_status,
        started_at=started_at,
        ended_at=ended_at,
    )


async def _kill(
    cli: ContainerCli, name: str, process: ContainerProcess, reading_stderr: asyncio.Task[None]
) -> None:
    """Kill the container and reap the CLI, still draining both pipes: a CLI blocked writing
    to a full one would never exit."""
    drain_stdout = asyncio.create_task(_drain(process.stdout))
    drain_stderr = (
        asyncio.create_task(_drain(process.stderr))
        if reading_stderr.cancelled()
        else reading_stderr
    )
    wait_task = asyncio.create_task(process.wait())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _KILL_DEADLINE
    try:
        while not wait_task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    await cli.kill(name)
            except TimeoutError:
                break
            if wait_task.done():
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, _ = await asyncio.wait({wait_task}, timeout=min(_KILL_RETRY_INTERVAL, remaining))
            if done:
                break
        if wait_task.done():
            await asyncio.wait({drain_stdout, drain_stderr}, timeout=_KILL_RETRY_INTERVAL)
        else:
            if isinstance(process, _Subprocess):
                process.kill_local()
            await asyncio.wait({wait_task}, timeout=_KILL_RETRY_INTERVAL)
    finally:
        for task in (wait_task, drain_stdout, drain_stderr):
            if not task.done():
                task.cancel()
        await asyncio.gather(wait_task, drain_stdout, drain_stderr, return_exceptions=True)


async def _drain(stream: asyncio.StreamReader) -> None:
    while await stream.read(_CHUNK):
        pass


async def _records(
    stdout: asyncio.StreamReader, manifest: AdapterManifest, records: list[ContractRecord]
) -> bytes:
    """Parse the contract records on stdout into `records` line by line as they arrive,
    within the cap. Returns the last line if it doesn't end in a newline: a run that crashed
    may have cut it off, so it is only parsed once the exit status says the run succeeded."""
    pending = bytearray()
    total = 0
    while chunk := await stdout.read(_CHUNK):
        total += len(chunk)
        if total > STDOUT_CAP:
            raise AdapterRunError(
                f"the {manifest.name} adapter wrote more than {STDOUT_CAP // 2**20} MiB to stdout"
            )
        start = len(pending)
        pending += chunk
        end = pending.find(b"\n", start)
        line_start = 0
        while end != -1:
            records.append(_parse(bytes(pending[line_start:end]), len(records) + 1, manifest))
            line_start = end + 1
            end = pending.find(b"\n", line_start)
        del pending[:line_start]
    return bytes(pending)


def _parse(line: bytes, number: int, manifest: AdapterManifest) -> ContractRecord:
    def malformed(detail: str) -> AdapterRunError:
        return AdapterRunError(
            f"line {number} of the {manifest.name} adapter's output isn't a contract record: "
            f"{detail}"
        )

    try:
        return parse_record(line.decode())
    except UnicodeDecodeError:
        raise malformed("it isn't UTF-8") from None
    except ValidationError as error:
        problem = error.errors()[0]
        location = ".".join(str(part) for part in problem["loc"])
        raise malformed(f"{location}: {problem['msg']}" if location else problem["msg"]) from None


class _Stderr:
    """Stderr as it arrives: kept whole for the artifact, and its tail for an error."""

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()

    async def read(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(_CHUNK):
            if len(self._head) < STDERR_CAP:
                self._head += chunk[: STDERR_CAP - len(self._head)]
            self._tail += chunk
            del self._tail[:-_STDERR_TAIL_BYTES]

    def head(self) -> bytes:
        return bytes(self._head)

    def tail(self) -> list[str]:
        text = self._tail.decode(errors="replace")
        return text.splitlines()[-STDERR_TAIL_LINES:]


def _failure(manifest: AdapterManifest, flags: _Flags, exit_status: int, tail: list[str]) -> str:
    message = f"the {manifest.name} adapter run exited with status {exit_status}"
    if exit_status == _DOCKER_ERROR and any(str(flags.run_dir) in line for line in tail):
        message = (
            f"{Path(flags.cli).name} couldn't mount the run directory {flags.run_dir} into the "
            f"{manifest.name} container. If your runtime runs in a VM (Colima, Lima), it shares "
            "only some host paths, usually your home directory: move the project there, or "
            "share its path with the VM"
        )
    if tail:
        message += "; its stderr ended with:\n" + "\n".join(f"  {line}" for line in tail)
    return message


def _remove(run_dir: Path) -> None:
    """Remove the run directory, even if the container left directories unreadable or read-only."""
    if not run_dir.exists():
        return
    # Restore owner rwx top-down on `run_dir` and every real subdirectory inside it without
    # following symlinks, and never touch files, symlinks, or `run_dir.parent`. Once every
    # directory in the tree is readable and writable, `shutil.rmtree` removes everything in
    # one pass (including read-only files and symlinks).
    stack = [run_dir]
    while stack:
        directory = stack.pop()
        os.chmod(directory, stat.S_IRWXU)
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
    shutil.rmtree(run_dir)


class DockerCli:
    """The real container CLI: `container.cli` (`docker` by default) run as a subprocess."""

    def __init__(self, binary: str) -> None:
        self._binary = binary

    async def run(self, args: Sequence[str], *, stdin: bytes) -> ContainerProcess:
        process = await self._start(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return _Subprocess(process, stdin)

    async def kill(self, name: str) -> None:
        process = await self._start(
            "kill", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await process.wait()
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise

    async def has_image(self, reference: str) -> bool:
        process = await self._start(
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            reference,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return await process.wait() == 0

    async def _start(self, *args: str, **streams: int) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(self._binary, *args, **streams)  # ty: ignore[invalid-argument-type]
        except FileNotFoundError:
            raise RunnerError(
                f"the container CLI {self._binary!r} isn't installed or isn't on PATH; "
                "install Docker, OrbStack, Colima or Podman, or set container.cli"
            ) from None


class _Subprocess:
    """A `docker run` subprocess, with stdin written in the background."""

    def __init__(self, process: asyncio.subprocess.Process, stdin: bytes) -> None:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise ValueError("the container CLI must be started with all three streams piped")
        self._process = process
        self.stdout = process.stdout
        self.stderr = process.stderr
        self._stdin = asyncio.create_task(self._write(process.stdin, stdin))

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, data: bytes) -> None:
        # A container that exits without reading all of its input isn't an error here;
        # its exit status says how the run went.
        try:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    def kill_local(self) -> None:
        """Kill the local CLI subprocess if `docker kill` didn't stop it before the deadline."""
        with contextlib.suppress(ProcessLookupError):
            self._process.kill()

    async def wait(self) -> int:
        status = await self._process.wait()
        try:
            await asyncio.shield(self._stdin)
        except asyncio.CancelledError:
            if not self._stdin.cancelled():
                raise
        return status
