"""One container adapter run as a hardened `docker run` (ADR-0020)."""

import asyncio
import contextlib
import shlex
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from vante.adapters.base import AdapterManifest, AdapterRunError, RunnerError
from vante.adapters.images import PinnedImage
from vante.adapters.run import ResolvedRun
from vante.adapters.settings import TIMEOUT_SETTING, adapter_settings
from vante.container_runner._cleanup import try_remove_stale
from vante.container_runner._client import ContainerCli, ContainerProcess
from vante.container_runner._hardening import Host, Limits, effective_limits, refuse_root
from vante.container_runner._interrupts import uninterruptible
from vante.container_runner._mounts import DOCKER_ERROR, VM_SHARES, artifacts_mount
from vante.container_runner._network import (
    Route,
    open_route,
    refuse_https_proxy,
    require_forwarder,
)
from vante.container_runner._output import Stderr, drain, indented, parse_line, read_records
from vante.container_runner._process import KILL_DEADLINE
from vante.container_runner._run_directories import make_run_directory, remove_run_directory
from vante.progress import StepOutcome, track_step
from vante.schema import AdapterInput, ContractRecord

_KILL_RETRY_INTERVAL = 0.25
_ARTIFACTS_PLACEHOLDER = "<artifacts>"
_USER_PLACEHOLDER = "<uid>:<gid>"
_NETWORK_PLACEHOLDER = "<egress-network>"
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
    cli: ContainerCli, run: ResolvedRun, *, project: Path, forwarder: PinnedImage | None
) -> AsyncGenerator[ContainerRun]:
    """Do the container adapter run `run`; remove the run directory after.
    `forwarder` is the egress forwarder's image, for a proxied run.

    Raises `RunnerError` before the container starts when the run would be as root, an image
    isn't present locally, or the egress forwarder can't be set up or can't reach the proxy,
    and `AdapterRunError` when the run fails.
    """
    manifest, config, egress = run.manifest, run.config, run.egress
    image = manifest.image
    if image is None:
        raise ValueError(f"{manifest.name} isn't a container adapter")
    refuse_root(manifest.name)
    refuse_https_proxy(
        egress,
        f". Pin {manifest.name} to an http:// or socks5h:// profile in [egress.adapters]",
    )
    if not await cli.has_image(image.by_digest):
        raise RunnerError(
            f"the {manifest.name} image isn't present locally; "
            f"run `vante tools pull {manifest.name}`"
        )
    if egress.proxy is not None:
        await require_forwarder(
            cli, forwarder, f"run {manifest.name} under the egress profile {egress.profile}"
        )
    await try_remove_stale(cli)
    limits = effective_limits(manifest, config)
    host = Host.leased(config, limits.timeout.total_seconds())
    run_dir = make_run_directory(project, host.token)
    try:
        async with open_route(cli, host, egress, forwarder) as route:
            flags = _Flags(
                host=host,
                run_dir=run_dir,
                route=route,
                limits=limits,
                extra_args=config.container.extra_args,
                image=image,
            )
            stdin = AdapterInput(
                inputs=run.inputs,
                settings={
                    TIMEOUT_SETTING: _timeout_budget(limits.timeout),
                    **adapter_settings(manifest, config),
                },
                subject_hosts=run.subject_hosts,
            )
            with track_step(manifest.name, run.inputs, egress.label) as outcome:
                done = await _run(cli, flags, manifest, stdin.model_dump_json().encode(), outcome)
        yield done
    finally:
        await asyncio.to_thread(remove_run_directory, run_dir)


def _timeout_budget(timeout: timedelta) -> int:
    """The seconds the wrapper has to finish cleanly before `docker kill` fires."""
    timeout_s = int(timeout.total_seconds())
    return max(1, timeout_s - min(60, timeout_s // 10))


@dataclass(frozen=True, kw_only=True)
class _Flags:
    """Everything the tool's `docker run` argv is built from."""

    host: Host
    run_dir: Path
    route: Route
    limits: Limits
    extra_args: Sequence[str]
    image: PinnedImage

    @property
    def cli(self) -> str:
        return self.host.cli

    @property
    def name(self) -> str:
        return self.host.container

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
            *artifacts_mount(run_dir),
            "--network",
            network,
            *dns,
            *(arg for var in _CLEARED_PROXY_VARS for arg in ("-e", f"{var}=")),
            *(arg for var in self.route.env for arg in ("-e", var)),
            *self.extra_args,
            self.image.by_digest,
        ]


async def _run(
    cli: ContainerCli, flags: _Flags, manifest: AdapterManifest, stdin: bytes, outcome: StepOutcome
) -> ContainerRun:
    seconds = flags.limits.timeout.total_seconds()
    started_at = datetime.now(UTC)
    process = await cli.run(flags.args(), stdin=stdin, env=flags.route.env)
    records: list[ContractRecord] = []
    stderr = Stderr()
    reading_stderr = asyncio.create_task(stderr.read(process.stderr))
    finished = False
    try:
        async with asyncio.timeout(seconds):
            unterminated = await read_records(process.stdout, manifest.name, records)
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
            await uninterruptible(_kill(cli, flags.name, process, reading_stderr))
    ended_at = datetime.now(UTC)
    if exit_status != 0:
        tail = stderr.tail()
        if flags.route.redact is not None:
            tail = [flags.route.redact(line) for line in tail]
        raise AdapterRunError(_failure(manifest, flags, exit_status, tail))
    if unterminated:
        records.append(parse_line(unterminated, len(records) + 1, manifest.name))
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
    drain_stdout = asyncio.create_task(drain(process.stdout))
    drain_stderr = (
        asyncio.create_task(drain(process.stderr)) if reading_stderr.cancelled() else reading_stderr
    )
    exited = asyncio.create_task(process.wait())
    tasks = (exited, drain_stdout, drain_stderr)
    try:
        await _kill_until_exited(cli, name, exited)
        if exited.done():
            await asyncio.wait({drain_stdout, drain_stderr}, timeout=_KILL_RETRY_INTERVAL)
        else:
            process.kill_local()
            await asyncio.wait({exited}, timeout=_KILL_RETRY_INTERVAL)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await process.close()


async def _kill_until_exited(cli: ContainerCli, name: str, exited: asyncio.Task[int]) -> None:
    """Kill the container until the CLI has `exited` or the deadline passes: a kill does nothing
    while the container is still starting."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(KILL_DEADLINE):
            while not exited.done():
                await cli.kill(name)
                await asyncio.wait({exited}, timeout=_KILL_RETRY_INTERVAL)


def _failure(manifest: AdapterManifest, flags: _Flags, exit_status: int, tail: list[str]) -> str:
    message = f"the {manifest.name} adapter run exited with status {exit_status}"
    if exit_status == DOCKER_ERROR and any(str(flags.run_dir) in line for line in tail):
        message = (
            f"{Path(flags.cli).name} couldn't mount the run directory {flags.run_dir} into the "
            f"{manifest.name} container. {VM_SHARES}"
        )
    if tail:
        message += f"; its stderr ended with:\n{indented(tail)}"
    return message
