"""A fake `ContainerCli`: records what vante asks the container CLI to do, runs nothing.

pytest never runs Docker (ADR-0020). The fake replays a canned run instead: it writes the
files the container would write into the mounted run directory, then serves the canned
stdout and stderr and exits with the canned status. A run that hangs only ends when it is
killed, like a container that outlasts its timeout. Like the real CLI, a run's process only
exits once its stdout and stderr have been read to the end.

The other commands a proxied run needs (`network create`, the forwarder's `run -d`, `exec`,
`inspect` and so on) go through `call`, which answers from canned results. `image_size` and
`pull` answer from `sizes` and `pull_errors`, and a pull makes an image present. `log` keeps
every command vante asked for, in order, so tests can assert the egress network's lifecycle.
"""

import asyncio
import csv
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from vante.adapters.base import RunnerError
from vante.container_runner import Completed, PullError
from vante.schema import ContractRecord, serialize_record

KILLED = 137
"""The exit status `docker run` reports for a container stopped by `docker kill`."""

DAEMON_DOWN = (
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
    "Is the docker daemon running?"
)
"""What a Docker CLI says when it can't reach the daemon."""

DOCKER_INFO = {
    "ServerVersion": "29.8.2",
    "OperatingSystem": "OrbStack",
    "Name": "orbstack",
    "SecurityOptions": ["name=seccomp,profile=builtin", "name=cgroupns"],
}
"""What a local, rootful Docker daemon says about itself, in part."""

DEFAULT_SIZE = 100_000_000
"""The size of a present image the fake has no size for: 100 MB."""


def jsonl(*records: ContractRecord) -> bytes:
    """Records as an adapter prints them on stdout: one JSON object per line."""
    return b"".join(f"{serialize_record(record)}\n".encode() for record in records)


@dataclass
class FakeRun:
    """One `docker run` vante asked for."""

    args: tuple[str, ...]
    """The arguments after the CLI binary, starting with `run`."""
    stdin: bytes
    run_dir: Path
    """The host directory mounted at `/artifacts`."""
    env: Mapping[str, str]
    """The variables set for the CLI, which `-e NAME` passes into the container by name."""


@dataclass
class FakeCall:
    """One other command vante asked the container CLI for."""

    args: tuple[str, ...]
    env: Mapping[str, str]


class _FakeProcess:
    def __init__(
        self,
        stdout: bytes,
        stderr: bytes,
        exit_status: int,
        *,
        hangs: bool,
        stderr_hangs: bool = False,
    ) -> None:
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._exit_status = exit_status
        self._done = asyncio.Event()
        self.killed_locally = False
        self.closed = False
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        if stderr_hangs:
            self.stdout.feed_eof()
        elif not hangs:
            self._finish(exit_status)

    def _finish(self, exit_status: int) -> None:
        if self._done.is_set():
            return
        self._exit_status = exit_status
        if not self.stdout.at_eof():
            self.stdout.feed_eof()
        if not self.stderr.at_eof():
            self.stderr.feed_eof()
        self._done.set()

    def kill(self) -> None:
        self._finish(KILLED)

    def kill_local(self) -> None:
        self.killed_locally = True
        self._finish(KILLED)

    async def close(self) -> None:
        self.closed = True

    async def wait(self) -> int:
        await self._done.wait()
        # Like the real CLI, which can't exit while it is blocked writing to a full pipe.
        while not (self.stdout.at_eof() and self.stderr.at_eof()):
            await asyncio.sleep(0.001)
        return self._exit_status


@dataclass
class FakeContainerCli:
    """Replays one canned container run for every `run`, and records every call."""

    stdout: bytes | Callable[[FakeRun], bytes] = b""
    """What the run writes to stdout, or a function of the run that returns it (and may
    write to its run directory, like the container would)."""
    stderr: bytes | Callable[[FakeRun], bytes] = b""
    """What the run writes to stderr, or a function of the run that returns it."""
    exit_status: int = 0
    hangs: bool = False
    """Whether the run keeps going until it is killed."""
    stderr_hangs: bool = False
    """Whether stdout reaches EOF while stderr stays open until the container is killed."""
    ignore_kills: int = 0
    """How many `kill` calls for a container do nothing before one stops it (startup race)."""
    kill_hangs: bool = False
    """Whether `kill` hangs forever instead of returning, like a stalled container daemon."""
    writes: Mapping[str, bytes] = field(default_factory=dict)
    """Files the container writes into its run directory, by path under `/artifacts`."""
    prepare: Callable[[Path], None] | None = None
    """Anything else the container does to its run directory."""
    missing_images: set[str] = field(default_factory=set)
    """The image references by digest that aren't present locally; every other one is. A
    pull makes one present."""
    tagged: set[str] = field(default_factory=set)
    """The `repository:tag` references that are present locally; no other one is."""
    forwarder_ip: str = "172.30.0.2"
    """What `inspect` answers for the forwarder's address on the egress network."""
    daemon: str = "OrbStack\torbstack"
    """What `info` answers: the daemon's operating system and name, tab-separated."""
    info: Mapping[str, object] = field(default_factory=lambda: dict(DOCKER_INFO))
    """What `info --format '{{json .}}'` answers, as JSON."""
    context_host: str = "unix:///var/run/docker.sock"
    """What `context inspect` answers: the current Docker context's endpoint."""
    unmountable: bool = False
    """Whether the runtime can't mount the project, as with Colima and a path outside `~`. A
    `run` that mounts a directory otherwise creates the file its last argument names there."""
    not_installed: bool = False
    """Whether the CLI binary isn't on PATH, so every command fails to start."""
    leftovers: str = ""
    """What `ps -a` answers: labelled containers, one `<name>\t<expires>` per line."""
    leftover_networks: str = ""
    """What `network ls` answers: labelled networks, one `<name>\t<expires>` per line."""
    results: Mapping[str, Completed] = field(default_factory=dict)
    """Canned results by command (`"network create"`, `"exec"`, ...), overriding the rest."""
    hanging: set[str] = field(default_factory=set)
    """Commands that never return, like a stalled container daemon."""
    on_call: Callable[[tuple[str, ...]], Awaitable[None]] | None = None
    """Optional hook awaited inside `call` before the command completes."""
    sizes: Mapping[str, int] = field(default_factory=dict)
    """The size in bytes of each image reference; any other present image has `DEFAULT_SIZE`."""
    pull_errors: Mapping[str, str] = field(default_factory=dict)
    """The image references whose pull fails, with the message the failure has."""
    pull_output: Sequence[str] = ()
    """The progress lines a pull reports."""

    runs: list[FakeRun] = field(default_factory=list)
    kills: list[str] = field(default_factory=list)
    inspected: list[str] = field(default_factory=list)
    calls: list[FakeCall] = field(default_factory=list)
    log: list[tuple[str, ...]] = field(default_factory=list)
    """Every command vante asked for, in order, as the argv after the CLI binary."""
    pulls: list[str] = field(default_factory=list)
    pull_platforms: list[str | None] = field(default_factory=list)
    processes: dict[str, _FakeProcess] = field(default_factory=dict)
    """The process of each run, by container name."""

    def _start(self) -> None:
        if self.not_installed:
            raise RunnerError(
                "the container CLI 'docker' isn't installed or isn't on PATH; "
                "install Docker, OrbStack, Colima or Podman, or set container.cli"
            )

    async def has_image(self, reference: str) -> bool:
        self._start()
        self.inspected.append(reference)
        self.log.append(("image", "inspect", "--format", "{{.Id}}", reference))
        if "@" not in reference:
            return reference in self.tagged
        return reference not in self.missing_images

    async def call(self, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> Completed:
        self._start()
        self.calls.append(FakeCall(args=tuple(args), env=dict(env or {})))
        self.log.append(tuple(args))
        command = " ".join(args[:2]) if args[0] == "network" else args[0]
        if self.on_call is not None:
            await self.on_call(tuple(args))
        if command in self.hanging:
            await asyncio.Event().wait()
        if command in self.results:
            return self.results[command]
        if command == "run" and "--mount" in args:
            return self._mounting_run(args)
        answers = {
            "inspect": self.forwarder_ip + "\n",
            "info": (json.dumps(self.info) if "{{json .}}" in args else self.daemon) + "\n",
            "context": self.context_host + "\n",
            "ps": self.leftovers,
            "network ls": self.leftover_networks,
            # An egress network whose gateway is isolated: no `Gateway` in its IPAM config.
            "network inspect": '[{"Subnet":"172.30.0.0/16"}]\n',
        }
        return Completed(exit_status=0, stdout=answers.get(command, ""), stderr="")

    def _mounting_run(self, args: Sequence[str]) -> Completed:
        run_dir = _mounted_run_dir(args)
        if self.unmountable:
            return Completed(
                exit_status=125,
                stdout="",
                stderr='docker: Error response from daemon: invalid mount config for type "bind": '
                f"bind source path does not exist: {run_dir}\n",
            )
        if args[-1].startswith("/artifacts/"):
            (run_dir / args[-1].removeprefix("/artifacts/")).touch()
        return Completed(exit_status=0, stdout="", stderr="")

    async def image_size(self, reference: str) -> int | None:
        self._start()
        self.inspected.append(reference)
        self.log.append(("image", "inspect", "--format", "{{.Size}}", reference))
        if reference in self.missing_images:
            return None
        return self.sizes.get(reference, DEFAULT_SIZE)

    async def pull(
        self,
        reference: str,
        *,
        platform: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self._start()
        self.pulls.append(reference)
        self.pull_platforms.append(platform)
        self.log.append(("pull", reference))
        for line in self.pull_output:
            if progress is not None:
                progress(line)
        if reference in self.pull_errors:
            raise PullError(self.pull_errors[reference])
        self.missing_images.discard(reference)

    async def run(
        self, args: Sequence[str], *, stdin: bytes, env: Mapping[str, str] | None = None
    ) -> _FakeProcess:
        run = FakeRun(
            args=tuple(args), stdin=stdin, run_dir=_mounted_run_dir(args), env=dict(env or {})
        )
        self.runs.append(run)
        self.log.append(tuple(args))
        for name, content in self.writes.items():
            path = run.run_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        if self.prepare is not None:
            self.prepare(run.run_dir)
        stdout = self.stdout if isinstance(self.stdout, bytes) else self.stdout(run)
        stderr = self.stderr if isinstance(self.stderr, bytes) else self.stderr(run)
        process = _FakeProcess(
            stdout,
            stderr,
            self.exit_status,
            hangs=self.hangs,
            stderr_hangs=self.stderr_hangs,
        )
        self.processes[args[args.index("--name") + 1]] = process
        return process

    async def kill(self, name: str) -> None:
        self.kills.append(name)
        self.log.append(("kill", name))
        if self.kill_hangs:
            await asyncio.Event().wait()
        if self.kills.count(name) <= self.ignore_kills:
            return
        process = self.processes.get(name)
        if process is not None:
            process.kill()


def _mounted_run_dir(args: Sequence[str]) -> Path:
    mount = args[args.index("--mount") + 1]
    [fields] = csv.reader([mount])
    options = dict(option.split("=", 1) for option in fields)
    assert options["dst"] == "/artifacts", mount
    return Path(options["src"])
