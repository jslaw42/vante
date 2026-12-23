"""Mounting the run directory, and checking that the container runtime really does."""

import asyncio
import csv
import io
from collections.abc import Sequence
from pathlib import Path

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage
from vante.config import Config
from vante.container_runner._cleanup import tear_down
from vante.container_runner._client import Completed, ContainerCli
from vante.container_runner._hardening import HELPER_RESOURCES, Host, refuse_root
from vante.container_runner._run_directories import make_run_directory, remove_run_directory

DOCKER_ERROR = 125
"""The exit status `docker run` and `podman run` use when the container didn't start."""
VM_SHARES = (
    "If your runtime runs in a VM (Colima, Lima), it shares only some host paths, usually "
    "your home directory: move the project there, or share its path with the VM"
)
_MOUNT_CHECK_DEADLINE = 60.0
"""Seconds the mount check's container may take, startup included."""
_CREATE_FILE = "import sys; open(sys.argv[1], 'x').close()"
_MOUNT_CHECK_FILE = "vante-mount-check"
"""The file the mount check's container creates in its run directory."""


def artifacts_mount(source: str) -> list[str]:
    """The flags that mount `source` at `/artifacts`. The value is CSV, so a path with a comma
    or a quote stays one field."""
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(["type=bind", f"src={source}", "dst=/artifacts"])
    return ["--mount", out.getvalue()]


async def check_mount(cli: ContainerCli, config: Config, project: Path, image: PinnedImage) -> None:
    """Check that the runtime mounts `project`'s run directories as a run mounts them.

    A container from `image`, which must be present, starts with the run's hardening and no
    network, and creates a file in a fresh run directory; the host then looks for it. Nothing
    is pulled and nothing leaves the machine. Raises `RunnerError` saying why the mount
    doesn't work, with a hint for a runtime in a VM that doesn't share the project's path.
    """
    refuse_root()
    host = Host.leased(config, _MOUNT_CHECK_DEADLINE)
    try:
        run_dir = make_run_directory(project, host.token)
    except OSError as error:
        raise RunnerError(
            f"vante couldn't create a run directory in the project: {error}"
        ) from None
    try:
        done = await _create_file(cli, host, run_dir, config.container.extra_args, image)
        _refuse_failure(done, Path(host.cli).name, run_dir)
    finally:
        await asyncio.to_thread(remove_run_directory, run_dir)


async def _create_file(
    cli: ContainerCli, host: Host, run_dir: Path, extra_args: Sequence[str], image: PinnedImage
) -> Completed:
    """Run the container that creates the mount check's file, within its deadline."""
    args = [
        "run",
        "--rm",
        "--pull",
        "never",
        "--name",
        host.container,
        *host.labels,
        *host.hardening(HELPER_RESOURCES, user=host.user),
        *artifacts_mount(str(run_dir)),
        "--network",
        "none",
        *extra_args,
        "--entrypoint",
        "python3",
        image.by_digest,
        "-I",
        "-c",
        _CREATE_FILE,
        f"/artifacts/{_MOUNT_CHECK_FILE}",
    ]
    try:
        async with asyncio.timeout(_MOUNT_CHECK_DEADLINE):
            return await cli.call(args)
    except TimeoutError:
        await tear_down(cli, None, [host.container])
        raise RunnerError(
            f"the mount check's container took longer than {_MOUNT_CHECK_DEADLINE:g} s"
        ) from None
    except (asyncio.CancelledError, KeyboardInterrupt):
        await tear_down(cli, None, [host.container])
        raise


def _refuse_failure(done: Completed, binary: str, run_dir: Path) -> None:
    """Raise `RunnerError` unless the container succeeded and its file is in `run_dir`."""
    if done.exit_status == DOCKER_ERROR and str(run_dir) in done.stderr:
        raise RunnerError(f"{binary} couldn't mount {run_dir} into a container. {VM_SHARES}")
    if done.exit_status != 0:
        message = f"the mount check's container exited with status {done.exit_status}"
        if reason := done.stderr.strip().splitlines()[-1:]:
            message += f": {reason[0]}"
        raise RunnerError(message)
    if not (run_dir / _MOUNT_CHECK_FILE).is_file():
        raise RunnerError(
            f"{binary} mounted something other than {run_dir} into the container. {VM_SHARES}"
        )
