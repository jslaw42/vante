"""What the container daemon says about itself."""

import asyncio
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vante.container_runner._client import ContainerCli

_VM_DAEMONS = ("colima", "lima-")
"""`docker info` names of daemons that run in a Lima VM, even on a Linux host."""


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


async def is_native_linux(cli: ContainerCli, binary: str) -> bool:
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
