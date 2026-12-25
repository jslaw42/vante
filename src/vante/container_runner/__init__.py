"""The container runner: one container adapter run as a hardened `docker run` (ADR-0020).

`container_run` starts the adapter's pinned image with the fixed hardening flags, writes the
run's `AdapterInput` to stdin, and reads the contract records from stdout. What it yields is
everything ingest needs: the records, the run directory the container wrote its captures to,
the recorded command, and stderr. The run directory is removed when the `async with` ends,
after ingest, whether the run succeeded or not.

A run fails with `AdapterRunError`, and nothing of it may be ingested, when the container
outlasts its timeout (it is killed first), exits non-zero, writes more than the stdout cap, or
writes a line that isn't a contract record. A cancelled run kills its container too, then lets
the cancellation through.

Containers are reached only through `ContainerCli`: `DockerCli` runs the `container.cli` binary,
and tests pass a fake. The package also exports the checks and the cleanup `vante doctor` and
others need: whether the daemon answers, whether a project mounts, whether a proxy is
reachable, and what earlier runs left behind.
"""

from vante.container_runner._cleanup import Leftover, LeftoverState, remove_stale
from vante.container_runner._client import (
    Completed,
    ContainerCli,
    ContainerProcess,
    DockerCli,
    PullError,
)
from vante.container_runner._daemon import DaemonAnswer, ask_daemon
from vante.container_runner._hardening import Limits, override_limits, refuse_root
from vante.container_runner._mounts import check_mount
from vante.container_runner._network import check_egress_path
from vante.container_runner._run import ContainerRun, container_run
from vante.container_runner._run_directories import (
    leftover_run_directories,
    remove_leftover_run_directories,
)

__all__ = [
    "Completed",
    "ContainerCli",
    "ContainerProcess",
    "ContainerRun",
    "DaemonAnswer",
    "DockerCli",
    "Leftover",
    "LeftoverState",
    "Limits",
    "PullError",
    "ask_daemon",
    "check_egress_path",
    "check_mount",
    "container_run",
    "leftover_run_directories",
    "override_limits",
    "refuse_root",
    "remove_leftover_run_directories",
    "remove_stale",
]
