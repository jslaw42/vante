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

Under a proxy profile the run is proxied (ADR-0021): the container joins a per-run
`--internal` network, `vante-egress-<token>`, whose only other member is the egress
forwarder, a relay with a second leg on the bridge that passes its traffic to the proxy. The
container gets no DNS of its own (`--dns 127.0.0.1`) and the proxy as `ADAPTER_PROXY`,
pointed at the forwarder's IP. The proxy's address reaches the forwarder only through its
environment, and `ADAPTER_PROXY` reaches the container the same way, so neither is in argv
or the recorded command. A probe from the forwarder checks the proxy is reachable before the
container starts; if it isn't, the run is refused, never sent direct. The forwarder and the
network are removed however the run ends.

Everything vante starts carries `vante.run=<token>` and a `vante.expires=<unix time>` lease,
which is past only once the run would have ended in any case. Each run starts by removing
the labelled containers and networks whose lease is past: leftovers of a run that vante
couldn't clean up after, because it was killed, say.
"""

import asyncio
import contextlib
import csv
import io
import json
import os
import secrets
import shlex
import shutil
import signal
import stat
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import Any, Protocol

from pydantic import JsonValue, ValidationError

from vante.adapters.base import (
    AdapterManifest,
    AdapterRunError,
    InputEntity,
    Resources,
    RunnerError,
)
from vante.adapters.images import PinnedImage
from vante.config import Config
from vante.egress import Egress, is_loopback, proxy_address, proxy_via, shown_proxy
from vante.errors import VanteError
from vante.progress import StepOutcome, track_step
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
_LEASE_MARGIN = 300
"""Seconds a run's lease outlasts its timeout: setup, the kill deadline and teardown."""
_CLEANUP_DEADLINE = 30.0
"""Seconds removing stale leftovers, or a run's forwarder and network, may take."""
_SETUP_DEADLINE = 120.0
"""Seconds setting up a proxied run's egress network and forwarder may take. With the kill
and cleanup deadlines it stays inside `_LEASE_MARGIN`, so no other vante removes a live run
as stale."""
_LOOPBACK_ALIAS = "host.docker.internal"
"""The name a container reaches the host by, which a loopback proxy is rewritten to."""
_FORWARDER_PORT = 1080
"""Where the egress forwarder listens on the egress network."""
_FORWARDER_PROBE = ("python3", "-I", "-B", "/opt/vante/forwarder.py", "--probe")
_FORWARDER_RESOURCES = Resources(memory=64 * 2**20, cpus=0.5, pids=64, tmpfs_size=16 * 2**20)
"""The forwarder is a small asyncio relay: one process, one thread, little memory."""
_ISOLATED_GATEWAY = (
    "-o",
    "com.docker.network.bridge.gateway_mode_ipv4=isolated",
    "-o",
    "com.docker.network.bridge.gateway_mode_ipv6=isolated",
)
"""An `--internal` network still has a gateway: an address on the host itself, which reaches
every host service listening on all interfaces. Isolated, the network has none (Docker 28)."""
_NO_DNS = "127.0.0.1"
"""The proxied container's DNS server: its own loopback, where nothing answers."""
_VM_SHARES = (
    "If your runtime runs in a VM (Colima, Lima), it shares only some host paths, usually "
    "your home directory: move the project there, or share its path with the VM"
)
_MOUNT_CHECK_DEADLINE = 60.0
"""Seconds the mount check's container may take, startup included."""
_CREATE_FILE = "import sys; open(sys.argv[1], 'x').close()"
_VM_DAEMONS = ("colima", "lima-")
"""`docker info` names of daemons that run in a Lima VM, even on a Linux host."""


class ContainerProcess(Protocol):
    """A running `docker run`: its output streams and its exit status."""

    @property
    def stdout(self) -> asyncio.StreamReader: ...

    @property
    def stderr(self) -> asyncio.StreamReader: ...

    async def wait(self) -> int:
        """Wait for the container CLI to exit and return its exit status."""
        ...


class PullError(VanteError):
    """The container CLI couldn't pull an image."""


@dataclass(frozen=True, kw_only=True)
class Completed:
    """A container CLI command that ran to its end: its exit status and output."""

    exit_status: int
    stdout: str
    stderr: str

    @property
    def reason(self) -> str:
        """What the command said last: its last line on stderr, or its exit status if stderr is
        empty. Used to say why a command failed or gave no useful answer."""
        lines = self.stderr.strip().splitlines()
        return lines[-1].strip() if lines else f"exit status {self.exit_status}"


class ContainerCli(Protocol):
    """The container CLI, as vante uses it: run, kill, image inspection and pulls, and
    `call` for every other command (networks, the egress forwarder, cleanup).

    Only `vante tools pull` pulls; the container runner never does (ADR-0020).
    """

    async def run(
        self, args: Sequence[str], *, stdin: bytes, env: Mapping[str, str] | None = None
    ) -> ContainerProcess:
        """Start the CLI with `args` (`run …`), and write `stdin` to it, then close it.

        `env` is added to the CLI's environment, for `-e NAME` to pass by name.
        """
        ...

    async def call(self, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> Completed:
        """Run the CLI with `args` to its end, with `env` added to its environment."""
        ...

    async def kill(self, name: str) -> None:
        """Kill the container called `name`. A container that is already gone is no error."""
        ...

    async def has_image(self, reference: str) -> bool:
        """Whether the image `reference` is present locally, without pulling it."""
        ...

    async def image_size(self, reference: str) -> int | None:
        """The size in bytes of the local image `reference`, or `None` if it isn't present."""
        ...

    async def pull(
        self,
        reference: str,
        *,
        platform: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        """Pull the image `reference` from its registry, for `platform` if one is given, and
        report each line of the CLI's progress to `progress`. `PullError` if it fails."""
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
    defaults = Limits(resources=manifest.resources, timeout=manifest.timeout)
    return override_limits(manifest.name, defaults, config)


def override_limits(adapter: str, defaults: Limits, config: Config) -> Limits:
    """`defaults`, each overridden by `[adapters.<adapter>.limits]` where config sets it."""
    settings = config.adapters.get(adapter)
    if settings is None:
        return defaults
    overrides = settings.limits.model_dump(exclude_none=True)
    timeout = overrides.pop("timeout", defaults.timeout)
    return Limits(resources=replace(defaults.resources, **overrides), timeout=timeout)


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


def refuse_root(adapter: str, uid: int | None = None) -> None:
    """Refuse to run the container adapter `adapter` as root (UID 0).

    `uid` is the user vante runs as; `None` is the current process's.
    """
    if (os.getuid() if uid is None else uid) == 0:
        raise RunnerError(
            f"vante won't run the {adapter} container as root (UID 0); run vante as your own user"
        )


@dataclass(frozen=True, kw_only=True)
class DaemonAnswer:
    """What the container daemon said about itself, through `info`."""

    down: str | None = None
    """Why the daemon doesn't answer: the CLI's last error line, or vante's reading of
    `info`; `None` when it answers."""
    podman: bool = False
    info: Mapping[str, Any] = field(default_factory=dict)
    """`info`'s JSON; empty when the daemon doesn't answer."""

    def __post_init__(self) -> None:
        if self.down is not None and (self.podman or self.info):
            raise ValueError("a daemon that doesn't answer has no info and isn't Podman")


DAEMON_DEADLINE = 10.0
"""Seconds the container daemon may take to answer `info`. A wedged daemon then counts as one
that doesn't answer, instead of hanging `vante doctor` or every command that works out which
specialists can propose."""


async def ask_daemon(cli: ContainerCli, binary: str) -> DaemonAnswer:
    """Ask the container daemon behind `binary` about itself: whether it answers, and whether
    it is Podman. `RunnerError` if the CLI can't be started at all.

    Exiting 0 isn't enough: Docker CLIs before 28.1 exit 0 when they can't reach the daemon,
    and every CLI exits 0 with `ServerErrors` when the daemon answers `info` with an error.
    """
    name = Path(binary).name
    try:
        async with asyncio.timeout(DAEMON_DEADLINE):
            info = await cli.call(["info", "--format", "{{json .}}"])
    except TimeoutError:
        return DaemonAnswer(down=f"`{name} info` took longer than {DAEMON_DEADLINE:g} s")
    if info.exit_status != 0:
        return DaemonAnswer(down=info.reason)
    try:
        daemon = json.loads(info.stdout)
    except ValueError:
        daemon = None
    if not isinstance(daemon, dict):
        return DaemonAnswer(down=f"`{name} info` printed no JSON object")
    # Podman answers `info` with a `host` object, even behind a binary called `docker`.
    if name == "podman" or isinstance(daemon.get("host"), dict):
        return DaemonAnswer(podman=True, info=daemon)
    if errors := daemon.get("ServerErrors"):
        error = str(errors[-1] if isinstance(errors, list) else errors).strip()
        return DaemonAnswer(down=error or f"`{name} info` reports server errors")
    if not daemon.get("ServerVersion"):
        return DaemonAnswer(down=f"`{name} info` names no version")
    return DaemonAnswer(info=daemon)


@contextlib.asynccontextmanager
async def container_run(
    cli: ContainerCli,
    config: Config,
    manifest: AdapterManifest,
    inputs: Sequence[InputEntity],
    *,
    project: Path,
    egress: Egress,
    forwarder: PinnedImage | None,
    subject_hosts: Sequence[str] | None = None,
) -> AsyncGenerator[ContainerRun]:
    """Run the container adapter `manifest` over `inputs` with `egress`; remove the run
    directory after. `forwarder` is the egress forwarder's image, for a proxied run.
    `subject_hosts` goes into the input of a passive run (ADR-0033).

    Raises `RunnerError` before the container starts when the run would be as root, an image
    isn't present locally, or the egress forwarder can't be set up or can't reach the proxy,
    and `AdapterRunError` when the run fails.
    """
    image = manifest.image
    if image is None:
        raise ValueError(f"{manifest.name} isn't a container adapter")
    uid, gid = os.getuid(), os.getgid()
    refuse_root(manifest.name, uid)
    if _https(egress):
        raise RunnerError(
            f"{_HTTPS_PROXY.format(profile=egress.profile)}. Pin {manifest.name} to an http:// "
            "or socks5h:// profile in [egress.adapters]"
        )
    if not await cli.has_image(image.by_digest):
        raise RunnerError(
            f"the {manifest.name} image isn't present locally; "
            f"run `vante tools pull {manifest.name}`"
        )
    if egress.proxy is not None:
        await _require_forwarder(
            cli, forwarder, f"run {manifest.name} under the egress profile {egress.profile}"
        )
    await _remove_stale(cli)
    limits = effective_limits(manifest, config)
    token = secrets.token_hex(8)
    host = _Host(
        cli=config.container.cli,
        token=token,
        user=f"{uid}:{gid}",
        lease=int(time.time() + limits.timeout.total_seconds()) + _LEASE_MARGIN,
    )
    run_dir = project.resolve() / RUNS_DIR / token
    run_dir.mkdir(parents=True, mode=0o700)
    try:
        async with _route(cli, host, egress, forwarder) as route:
            flags = _Flags(
                host=host,
                run_dir=run_dir,
                route=route,
                limits=limits,
                extra_args=config.container.extra_args,
                image=image,
            )
            stdin = AdapterInput(
                inputs=tuple(inputs),
                settings={
                    "timeout_seconds": _timeout_budget(limits.timeout),
                    **_adapter_settings(manifest.name, config),
                },
                subject_hosts=None if subject_hosts is None else tuple(subject_hosts),
            )
            with track_step(manifest.name, inputs, egress.label) as outcome:
                run = await _run(cli, flags, manifest, stdin.model_dump_json().encode(), outcome)
        yield run
    finally:
        await asyncio.to_thread(_remove, run_dir)


_HTTPS_PROXY = (
    "the egress profile {profile} uses an https:// proxy, which container adapters can't use "
    "yet: the egress forwarder relays TCP, so a tool checking the proxy's certificate would "
    "see the forwarder's address instead"
)


def _https(egress: Egress) -> bool:
    return egress.proxy is not None and egress.proxy.scheme == "https"


async def _require_forwarder(cli: ContainerCli, forwarder: PinnedImage | None, doing: str) -> None:
    """Refuse a proxied run unless the egress forwarder's image is pinned and present."""
    if forwarder is None:
        raise RunnerError(f"images.lock pins no egress forwarder image, so vante can't {doing}")
    if not await cli.has_image(forwarder.by_digest):
        raise RunnerError(
            "the egress forwarder image isn't present locally; "
            "run `vante tools pull egress-forwarder`"
        )


async def check_egress_path(
    cli: ContainerCli, config: Config, egress: Egress, forwarder: PinnedImage | None
) -> None:
    """Check that a proxied container run under `egress` can reach its proxy.

    Sets up exactly what a proxied run sets up, the isolated egress network, the gateway
    check and the egress forwarder, probes the proxy from the forwarder, and tears it all
    down; no tool container starts. Raises `RunnerError` saying why the path doesn't work,
    with the advice for a loopback proxy on a native Linux daemon. Never sends anything
    direct: the probe only connects to the proxy.
    """
    if egress.proxy is None:
        raise ValueError(f"the egress profile {egress.profile} has no proxy")
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        raise RunnerError("vante won't run a container as root (UID 0); run vante as your own user")
    if _https(egress):
        raise RunnerError(_HTTPS_PROXY.format(profile=egress.profile))
    await _require_forwarder(cli, forwarder, f"check the egress profile {egress.profile}")
    host = _Host(
        cli=config.container.cli,
        token=secrets.token_hex(8),
        user=f"{uid}:{gid}",
        lease=int(time.time() + _SETUP_DEADLINE) + _LEASE_MARGIN,
    )
    async with _route(cli, host, egress, forwarder):
        pass


MOUNT_CHECK_FILE = "vante-mount-check"
"""The file the mount check's container creates in its run directory."""


async def check_mount(cli: ContainerCli, config: Config, project: Path, image: PinnedImage) -> None:
    """Check that the runtime mounts `project`'s run directories as a run mounts them.

    A container from `image`, which must be present, starts with the run's hardening and no
    network, and creates a file in a fresh run directory; the host then looks for it. Nothing
    is pulled and nothing leaves the machine. Raises `RunnerError` saying why the mount
    doesn't work, with a hint for a runtime in a VM that doesn't share the project's path.
    """
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        raise RunnerError("vante won't run a container as root (UID 0); run vante as your own user")
    token = secrets.token_hex(8)
    host = _Host(
        cli=config.container.cli,
        token=token,
        user=f"{uid}:{gid}",
        lease=int(time.time() + _MOUNT_CHECK_DEADLINE) + _LEASE_MARGIN,
    )
    name = f"vante-{token}"
    run_dir = project.resolve() / RUNS_DIR / token
    try:
        run_dir.mkdir(parents=True, mode=0o700)
    except OSError as error:
        raise RunnerError(
            f"vante couldn't create a run directory in the project: {error}"
        ) from None
    try:
        try:
            async with asyncio.timeout(_MOUNT_CHECK_DEADLINE):
                done = await cli.call(
                    [
                        "run",
                        "--rm",
                        "--pull",
                        "never",
                        "--name",
                        name,
                        *host.labels,
                        *host.hardening(_FORWARDER_RESOURCES, user=host.user),
                        "--mount",
                        _csv(["type=bind", f"src={run_dir}", "dst=/artifacts"]),
                        "--network",
                        "none",
                        *config.container.extra_args,
                        "--entrypoint",
                        "python3",
                        image.by_digest,
                        "-I",
                        "-c",
                        _CREATE_FILE,
                        f"/artifacts/{MOUNT_CHECK_FILE}",
                    ]
                )
        except TimeoutError:
            await _teardown(cli, None, [name])
            raise RunnerError(
                f"the mount check's container took longer than {_MOUNT_CHECK_DEADLINE:g} s"
            ) from None
        except (asyncio.CancelledError, KeyboardInterrupt):
            await _teardown(cli, None, [name])
            raise
        binary = Path(config.container.cli).name
        if done.exit_status == _DOCKER_ERROR and str(run_dir) in done.stderr:
            raise RunnerError(f"{binary} couldn't mount {run_dir} into a container. {_VM_SHARES}")
        if done.exit_status != 0:
            message = f"the mount check's container exited with status {done.exit_status}"
            if reason := done.stderr.strip().splitlines()[-1:]:
                message += f": {reason[0]}"
            raise RunnerError(message)
        if not (run_dir / MOUNT_CHECK_FILE).is_file():
            raise RunnerError(
                f"{binary} mounted something other than {run_dir} into the container. {_VM_SHARES}"
            )
    finally:
        await asyncio.to_thread(_remove, run_dir)


def _adapter_settings(name: str, config: Config) -> dict[str, JsonValue]:
    """Only non-secret settings may travel to an adapter on stdin."""
    if name == "maigret":
        return {"top_sites": config.maigret.top_sites}
    if name == "fetch-page":
        return {"user_agent": config.fetch_page.user_agent}
    return {}


def _timeout_budget(timeout: timedelta) -> int:
    """The seconds the wrapper has to finish cleanly before `docker kill` fires."""
    timeout_s = int(timeout.total_seconds())
    return max(1, timeout_s - min(60, timeout_s // 10))


@dataclass(frozen=True, kw_only=True)
class _Host:
    """What every container vante starts for one run shares."""

    cli: str
    token: str
    user: str
    """`<uid>:<gid>`, the analyst's."""
    lease: int
    """The unix time after which anything left of the run is stale."""

    @property
    def labels(self) -> list[str]:
        return ["--label", f"vante.run={self.token}", "--label", f"vante.expires={self.lease}"]

    def hardening(self, resources: Resources, *, user: str) -> list[str]:
        """ADR-0020's fixed hardening and the resource limits, `--read-only` to `--cpus`."""
        args = [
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
        return [
            *args,
            "--pids-limit",
            str(resources.pids),
            "--memory",
            str(resources.memory),
            "--cpus",
            f"{resources.cpus:g}",
        ]


@dataclass(frozen=True, kw_only=True)
class _Route:
    """How a run's container reaches the network: the bridge, or the egress forwarder."""

    network: str
    dns: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    """Variables the container gets by name (`-e NAME`), their values only in the CLI's
    environment."""
    redact: Callable[[str], str] | None = None
    """Hides the proxy's credentials in what the tool writes to stderr, which may log
    `ADAPTER_PROXY`."""

    def redacted(self, stderr: bytes) -> bytes:
        """`stderr` without the proxy's credentials; a direct run's is kept byte for byte."""
        if self.redact is None:
            return stderr
        text = stderr.decode(errors="surrogateescape")
        return self.redact(text).encode(errors="surrogateescape")


_DIRECT_ROUTE = _Route(network=_DIRECT_NETWORK)


@dataclass(frozen=True, kw_only=True)
class _Flags:
    """Everything the tool's `docker run` argv is built from."""

    host: _Host
    run_dir: Path
    route: _Route
    limits: Limits
    extra_args: Sequence[str]
    image: PinnedImage

    @property
    def cli(self) -> str:
        return self.host.cli

    @property
    def name(self) -> str:
        return f"vante-{self.host.token}"

    def args(self) -> list[str]:
        """The argv after the CLI binary: exactly ADR-0020's flags, then the extra args."""
        return self._args(
            run_dir=str(self.run_dir), user=self.host.user, network=self.route.network
        )

    def command(self) -> str:
        """The command line for the evidence, with the analyst's paths and IDs left out."""
        args = self._args(
            run_dir=_ARTIFACTS_PLACEHOLDER, user=_USER_PLACEHOLDER, network=_NETWORK_PLACEHOLDER
        )
        return shlex.join([Path(self.cli).name, *args])

    def _args(self, *, run_dir: str, user: str, network: str) -> list[str]:
        dns = [] if self.route.dns is None else ["--dns", self.route.dns]
        return [
            "run",
            "--rm",
            "-i",
            "--pull",
            "never",
            "--name",
            self.name,
            *self.host.labels,
            *self.host.hardening(self.limits.resources, user=user),
            "--mount",
            _csv(["type=bind", f"src={run_dir}", "dst=/artifacts"]),
            "--network",
            network,
            *dns,
            *(arg for var in _CLEARED_PROXY_VARS for arg in ("-e", f"{var}=")),
            *(arg for var in self.route.env for arg in ("-e", var)),
            *self.extra_args,
            self.image.by_digest,
        ]


@contextlib.asynccontextmanager
async def _route(
    cli: ContainerCli, host: _Host, egress: Egress, forwarder: PinnedImage | None
) -> AsyncGenerator[_Route]:
    """The run's route out: the bridge for ``direct``; for a proxy profile, an internal
    network and an egress forwarder that are removed when the `async with` ends."""
    if egress.proxy is None:
        yield _DIRECT_ROUTE
        return
    if forwarder is None:
        raise ValueError("a proxied run needs the egress forwarder's image")
    network = f"vante-egress-{host.token}"
    name = f"vante-forwarder-{host.token}"
    try:
        try:
            async with asyncio.timeout(_SETUP_DEADLINE):
                address = await _start_forwarder(cli, host, egress, forwarder, network, name)
        except TimeoutError:
            raise RunnerError(
                f"setting up the egress network took longer than {_SETUP_DEADLINE:g} s; "
                "the run is refused"
            ) from None
        yield _Route(
            network=network,
            dns=_NO_DNS,
            env={"ADAPTER_PROXY": proxy_via(egress, address, _FORWARDER_PORT)},
            redact=egress.redact,
        )
    finally:
        await _teardown(cli, network, [name, f"vante-{host.token}"])


async def _start_forwarder(
    cli: ContainerCli, host: _Host, egress: Egress, forwarder: PinnedImage, network: str, name: str
) -> str:
    """Create the egress network, start the forwarder on it and probe the proxy through it.
    Returns the forwarder's address on the egress network; any failure refuses the run."""
    await _must(
        cli,
        ["network", "create", "--internal", *_ISOLATED_GATEWAY, *host.labels, network],
        "create the egress network",
    )
    await _refuse_gateway(cli, network)
    upstream, port = proxy_address(egress)
    loopback = is_loopback(upstream)
    native = loopback and await _native_linux_daemon(cli, host.cli)
    await _must(
        cli,
        [
            "run",
            "-d",
            "--rm",
            "--pull",
            "never",
            "--name",
            name,
            *host.labels,
            *host.hardening(_FORWARDER_RESOURCES, user=host.user),
            "--network",
            network,
            *(["--add-host", f"{_LOOPBACK_ALIAS}:host-gateway"] if native else []),
            "-e",
            "UPSTREAM_HOST",
            "-e",
            "UPSTREAM_PORT",
            forwarder.by_digest,
        ],
        "start the egress forwarder",
        env={
            "UPSTREAM_HOST": _LOOPBACK_ALIAS if loopback else upstream,
            "UPSTREAM_PORT": str(port),
        },
    )
    await _must(cli, ["network", "connect", _DIRECT_NETWORK, name], "connect the egress forwarder")
    inspected = await _must(
        cli,
        [
            "inspect",
            "--format",
            f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}',
            name,
        ],
        "find the egress forwarder's address",
    )
    address = inspected.stdout.strip()
    if not address:
        raise RunnerError(
            "vante couldn't find the egress forwarder's address on the egress network"
        )
    probe = await cli.call(["exec", name, *_FORWARDER_PROBE])
    if probe.exit_status != 0:
        raise RunnerError(_unreachable(egress, probe, native=native))
    return address


async def _refuse_gateway(cli: ContainerCli, network: str) -> None:
    """Refuse the run unless the egress network has no gateway to the host. A runtime that
    ignores `_ISOLATED_GATEWAY` (before Docker 28) still creates one."""
    inspected = await cli.call(["network", "inspect", "--format", "{{json .IPAM.Config}}", network])
    try:
        if inspected.exit_status != 0:
            raise ValueError(inspected.stderr.strip() or f"exit status {inspected.exit_status}")
        config = json.loads(inspected.stdout)
        if not isinstance(config, list):
            raise TypeError(f"unexpected IPAM config {inspected.stdout.strip()!r}")
        gateways = [entry.get("Gateway") for entry in config if isinstance(entry, dict)]
    except (ValueError, TypeError) as error:
        raise RunnerError(
            f"vante couldn't check the egress network for a gateway: {error}"
        ) from None
    if any(gateways):
        raise RunnerError(
            "the egress network keeps a gateway to the host, so the tool could bypass the egress "
            "forwarder; proxied container runs need a runtime that isolates the gateway "
            "(Docker 28 or later)"
        )


async def _must(
    cli: ContainerCli, args: list[str], doing: str, *, env: Mapping[str, str] | None = None
) -> Completed:
    """Run a setup command; a failure refuses the run, naming what couldn't be done."""
    done = await cli.call(args, env=env)
    if done.exit_status != 0:
        message = f"vante couldn't {doing} (exit status {done.exit_status})"
        tail = done.stderr.strip().splitlines()[-STDERR_TAIL_LINES:]
        if tail:
            message += ":\n" + "\n".join(f"  {line}" for line in tail)
        raise RunnerError(message)
    return done


def _unreachable(egress: Egress, probe: Completed, *, native: bool) -> str:
    reason = probe.reason
    message = (
        f"the egress profile {egress.profile} can't reach its proxy {shown_proxy(egress)} "
        f"from the egress forwarder ({egress.redact(reason)}); the run is refused rather "
        "than sent direct"
    )
    if native:
        message += (
            ". With a native Linux Docker daemon, containers reach the host at the Docker "
            "bridge's address, so a proxy listening only on 127.0.0.1 can't be reached: bind "
            "it on the bridge too, for example `SocksPort 172.17.0.1:9050` for Tor"
        )
    return message


async def _native_linux_daemon(cli: ContainerCli, binary: str) -> bool:
    """Whether the container daemon runs natively on this Linux host, not in a VM.

    Docker Desktop, OrbStack, Colima and Podman machines run it in a VM, which reaches the
    host's loopback through `host.docker.internal`. A native daemon reaches the host only at
    the bridge's address, through `--add-host host.docker.internal:host-gateway` (ADR-0021).
    """
    if sys.platform != "linux":
        return False
    if Path(binary).name == "podman":
        return True
    info = await cli.call(["info", "--format", "{{.OperatingSystem}}\t{{.Name}}"])
    system, _, name = info.stdout.strip().partition("\t")
    return "Docker Desktop" not in system and not name.startswith(_VM_DAEMONS)


@dataclass
class _DeferredSigint:
    previous: Any
    active: int = 0
    received: bool = False

    def handle(self, _signum: int, _frame: FrameType | None) -> None:
        self.received = True


_deferred_sigint: _DeferredSigint | None = None


@contextlib.contextmanager
def _defer_sigint() -> Generator[None]:
    """Only the last concurrent cleanup may raise SIGINT, since KeyboardInterrupt
    stops the event loop even when raised inside an individual task.
    """
    global _deferred_sigint
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    guard = _deferred_sigint
    if guard is None:
        previous = signal.getsignal(signal.SIGINT)
        if previous is None or previous is signal.SIG_IGN:
            yield
            return
        guard = _DeferredSigint(previous)
        try:
            signal.signal(signal.SIGINT, guard.handle)
        except ValueError:
            yield
            return
        _deferred_sigint = guard
    guard.active += 1
    try:
        yield
    finally:
        guard.active -= 1
        if not guard.active:
            signal.signal(signal.SIGINT, guard.previous)
            _deferred_sigint = None
            if guard.received:
                raise KeyboardInterrupt


async def _uninterruptible(coro: Coroutine[Any, Any, None]) -> None:
    """Finish `coro` even if the calling task is cancelled or interrupted, then re-raise any
    `CancelledError` or `KeyboardInterrupt` that arrived while waiting.

    `coro` must bound itself with a deadline so a stuck operation can't hang forever.
    """
    task = asyncio.create_task(coro)
    interrupted: BaseException | None = None

    with _defer_sigint():
        while not task.done():
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, KeyboardInterrupt) as error:
                if interrupted is None or isinstance(error, KeyboardInterrupt):
                    interrupted = error
    if interrupted is not None:
        if not task.cancelled():
            task.exception()
        raise interrupted


async def _teardown(cli: ContainerCli, network: str | None, containers: list[str]) -> None:
    """Remove a run's containers and network, within a deadline, finishing before re-raising
    a cancellation or interrupt. Failures are left for the next run's stale cleanup: the lease
    labels say when they are stale."""

    async def remove() -> None:
        with contextlib.suppress(TimeoutError, RunnerError):
            async with asyncio.timeout(_CLEANUP_DEADLINE):
                await cli.call(["rm", "-f", *containers])
                if network is not None:
                    await cli.call(["network", "rm", network])

    await _uninterruptible(remove())


async def _remove_stale(cli: ContainerCli) -> None:
    """Remove labelled containers and networks whose lease is past, best effort."""
    with contextlib.suppress(TimeoutError, RunnerError):
        async with asyncio.timeout(_CLEANUP_DEADLINE):
            await remove_stale(cli)


class LeftoverState(StrEnum):
    """What became of something labelled `vante.run` that `remove_stale` found."""

    REMOVED = "removed"
    """Its lease was past, and it is gone."""
    NOT_REMOVED = "not removed"
    """Its lease was past, but the container CLI couldn't remove it."""
    UNLEASED = "unleased"
    """It has no lease, or one that can't be read: another vante may still be using it."""
    LIVE = "live"
    """Its lease isn't past: a run is using it."""


@dataclass(frozen=True, kw_only=True)
class Leftover:
    """A container or network labelled `vante.run`, and what `remove_stale` did with it."""

    kind: str
    """``container`` or ``network``."""
    name: str
    state: LeftoverState


async def remove_stale(cli: ContainerCli) -> list[Leftover]:
    """Remove the labelled containers and networks whose lease is past (ADR-0021), and say
    what was found. Anything unleased, or with a lease that can't be read, is left alone.

    Raises `RunnerError` when the container CLI can't list them; the caller sets a deadline.
    """
    now = time.time()
    # Both are listed before anything is removed, so a listing that fails hides no removal.
    listings = []
    for kind, listing, name_field, removal in (
        ("container", ["ps", "-a"], "{{.Names}}", ["rm", "-f"]),
        ("network", ["network", "ls"], "{{.Name}}", ["network", "rm"]),
    ):
        listed = await cli.call(
            [
                *listing,
                "--filter",
                "label=vante.run",
                "--format",
                f'{name_field}\t{{{{.Label "vante.expires"}}}}',
            ]
        )
        if listed.exit_status != 0:
            raise RunnerError(f"vante couldn't list the leftover {kind}s: {listed.reason}")
        listings.append((kind, removal, _leases(listed.stdout)))
    found = []
    for kind, removal, leases in listings:
        stale = [name for name, lease in leases.items() if lease is not None and lease < now]
        removed = stale and (await cli.call([*removal, *stale])).exit_status == 0
        for name, lease in leases.items():
            if lease is None:
                state = LeftoverState.UNLEASED
            elif lease >= now:
                state = LeftoverState.LIVE
            else:
                state = LeftoverState.REMOVED if removed else LeftoverState.NOT_REMOVED
            found.append(Leftover(kind=kind, name=name, state=state))
    return found


def _leases(listed: str) -> dict[str, int | None]:
    """The names in `<name>\t<lease>` lines, with their lease, or `None` if it can't be read."""
    leases: dict[str, int | None] = {}
    for line in listed.splitlines():
        name, _, lease = line.strip().partition("\t")
        if name:
            leases[name] = int(lease) if lease.isdigit() else None
    return leases


def _csv(fields: list[str]) -> str:
    """`--mount`'s value: CSV, so a path with a comma or a quote stays one field."""
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(fields)
    return out.getvalue()


async def _run(
    cli: ContainerCli, flags: _Flags, manifest: AdapterManifest, stdin: bytes, outcome: StepOutcome
) -> ContainerRun:
    seconds = flags.limits.timeout.total_seconds()
    started_at = datetime.now(UTC)
    process = await cli.run(flags.args(), stdin=stdin, env=flags.route.env)
    records: list[ContractRecord] = []
    stderr = _Stderr()
    reading_stderr = asyncio.create_task(stderr.read(process.stderr))
    finished = False
    try:
        async with asyncio.timeout(seconds):
            unterminated = await _records(process.stdout, manifest, records)
            await asyncio.shield(reading_stderr)
            exit_status = await process.wait()
            outcome.exit_status = exit_status
        finished = True
    except TimeoutError:
        raise AdapterRunError(
            f"the {manifest.name} adapter run timed out after {seconds:g} s"
        ) from None
    finally:
        if not finished:
            await _uninterruptible(_kill(cli, flags.name, process, reading_stderr))
    ended_at = datetime.now(UTC)
    if exit_status != 0:
        tail = stderr.tail()
        if flags.route.redact is not None:
            tail = [flags.route.redact(line) for line in tail]
        raise AdapterRunError(_failure(manifest, flags, exit_status, tail))
    if unterminated:
        records.append(_parse(unterminated, len(records) + 1, manifest))
    return ContainerRun(
        records=tuple(records),
        run_dir=flags.run_dir,
        command=flags.command(),
        image_digest=flags.image.digest,
        stderr=flags.route.redacted(stderr.head()),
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
        if isinstance(process, _Subprocess):
            await process.close()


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
            f"{manifest.name} container. {_VM_SHARES}"
        )
    if tail:
        message += "; its stderr ended with:\n" + "\n".join(f"  {line}" for line in tail)
    return message


def _runs_directory(project: Path) -> Path | None:
    """`<project>/artifacts/.runs` if it is a real directory under a real `artifacts/` directory.

    Refuses to follow a symlinked `artifacts` or `.runs` directory so cleanup and inspection
    never touch anything outside the project.
    """
    artifacts_dir = project / ARTIFACTS_DIR
    if artifacts_dir.is_symlink() or not artifacts_dir.is_dir():
        return None
    runs_dir = project / RUNS_DIR
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        return None
    return runs_dir


def leftover_run_directories(project: Path) -> tuple[str, ...]:
    """Sorted names of leftover entries under `<project>/artifacts/.runs/`, read-only."""
    runs_dir = _runs_directory(project)
    if runs_dir is None:
        return ()
    with os.scandir(runs_dir) as entries:
        return tuple(sorted(entry.name for entry in entries))


def remove_leftover_run_directories(project: Path) -> tuple[str, ...]:
    """Remove every leftover entry under `<project>/artifacts/.runs/` without following symlinks.

    Returns the sorted names of the entries removed; leaves `<project>/artifacts/.runs/` itself
    in place.
    """
    runs_dir = _runs_directory(project)
    if runs_dir is None:
        return ()
    with os.scandir(runs_dir) as entries:
        found = sorted(entries, key=lambda entry: entry.name)
    removed: list[str] = []
    for entry in found:
        path = Path(entry.path)
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            path.unlink()
        else:
            _remove(path)
        removed.append(entry.name)
    return tuple(removed)


def _remove(run_dir: Path) -> None:
    """Remove the run directory, even if the container left directories unreadable or read-only."""
    if run_dir.is_symlink():
        run_dir.unlink()
        return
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


def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """Kill `process` and its process group, unless `process` has already been reaped."""
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            process.kill()


def _close_pipes(process: asyncio.subprocess.Process) -> None:
    """Close `process`'s pipe transports so `wait()` doesn't wait on inherited pipe fds
    (on Python 3.12, `BaseSubprocessTransport` only finishes `wait()` once every pipe is
    disconnected). `asyncio.subprocess.Process` exposes no public way to close its pipes."""
    transport = getattr(process, "_transport", None)
    if transport is None:
        return
    for fd in (0, 1, 2):
        pipe = transport.get_pipe_transport(fd)
        if pipe is not None:
            pipe.close()


def _close_transport(process: asyncio.subprocess.Process) -> None:
    """Close `process`'s transport and pipes so nothing leaks or emits a `ResourceWarning`.
    `asyncio.subprocess.Process` exposes no public close method."""
    transport = getattr(process, "_transport", None)
    if transport is not None:
        with contextlib.suppress(PermissionError):
            transport.close()


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    """Kill `process`'s whole process group, close its pipes, and reap `process`."""
    _kill_process_group(process)
    _close_pipes(process)
    try:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_KILL_DEADLINE):
                await process.wait()
    finally:
        _close_transport(process)
    await asyncio.sleep(0)


class DockerCli:
    """The real container CLI: `container.cli` (`docker` by default) run as a subprocess."""

    def __init__(self, binary: str) -> None:
        self._binary = binary

    async def run(
        self, args: Sequence[str], *, stdin: bytes, env: Mapping[str, str] | None = None
    ) -> ContainerProcess:
        process = await self._start(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        return _Subprocess(process, stdin)

    async def call(self, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> Completed:
        process = await self._start(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await process.communicate()
        except BaseException:
            await _stop_process(process)
            raise
        return Completed(
            exit_status=await process.wait(),
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
        )

    async def kill(self, name: str) -> None:
        process = await self._start(
            "kill", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await process.wait()
        except BaseException:
            await _stop_process(process)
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
        try:
            return await process.wait() == 0
        except BaseException:
            await _stop_process(process)
            raise

    async def image_size(self, reference: str) -> int | None:
        inspected = await self.call(["image", "inspect", "--format", "{{.Size}}", reference])
        if inspected.exit_status != 0:
            return None
        try:
            return int(inspected.stdout.strip())
        except ValueError:
            return None

    async def pull(
        self,
        reference: str,
        *,
        platform: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        process = await self._start(
            "pull",
            *(["--platform", platform] if platform is not None else []),
            reference,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if process.stdout is None or process.stderr is None:
            raise ValueError("the container CLI must be started with stdout and stderr piped")

        async def report(stdout: asyncio.StreamReader) -> None:
            while line := await stdout.readline():
                if progress is not None and (text := line.decode(errors="replace").rstrip()):
                    progress(text)

        try:
            _, stderr = await asyncio.gather(report(process.stdout), process.stderr.read())
            exit_status = await process.wait()
        except BaseException:
            await _stop_process(process)
            raise
        if exit_status != 0:
            tail = stderr.decode(errors="replace").splitlines()[-STDERR_TAIL_LINES:]
            message = f"pulling {reference} failed with status {exit_status}"
            if tail:
                message += ":\n" + "\n".join(f"  {line}" for line in tail)
            raise PullError(message)

    async def _start(
        self, *args: str, env: Mapping[str, str] | None = None, **streams: int
    ) -> asyncio.subprocess.Process:
        environment = None if env is None else {**os.environ, **env}
        try:
            return await asyncio.create_subprocess_exec(
                self._binary,
                *args,
                env=environment,
                # Own session so terminal SIGINT reaches only vante, and vante decides what to kill.
                start_new_session=True,
                **streams,  # ty: ignore[invalid-argument-type]
            )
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
        """Kill the local CLI process group if `docker kill` didn't stop it before the deadline."""
        _kill_process_group(self._process)

    async def close(self) -> None:
        """Stop writing stdin and close the subprocess transport and its pipes."""
        try:
            if not self._stdin.done():
                self._stdin.cancel()
                stdin = self._process.stdin
                if stdin is not None and stdin.transport.get_write_buffer_size() > 0:
                    stdin.transport.abort()
                try:
                    await self._stdin
                except asyncio.CancelledError:
                    if not self._stdin.cancelled():
                        raise
        finally:
            _close_transport(self._process)
        await asyncio.sleep(0)

    async def wait(self) -> int:
        status = await self._process.wait()
        try:
            await asyncio.shield(self._stdin)
        except asyncio.CancelledError:
            if not self._stdin.cancelled():
                raise
        return status
