"""Whether the container runtime can mount the project."""

from collections.abc import Mapping
from pathlib import Path

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage
from vante.adapters.registry import EGRESS_FORWARDER, Registry
from vante.config import Config
from vante.container_runner import ContainerCli, check_mount
from vante.doctor._checks import Check, Status
from vante.doctor._runtime import Runtime


def image_to_mount_with(registry: Registry, present: Mapping[str, bool]) -> PinnedImage | None:
    """A pinned image that is present, the egress forwarder's if it is; `None` without one."""
    candidates = sorted(present, key=lambda image: (image != EGRESS_FORWARDER, image))
    return next((registry.images[c] for c in candidates if present[c]), None)


async def mount_check(
    cli: ContainerCli,
    config: Config,
    project: Path | None,
    runtime: Runtime,
    image: PinnedImage | None,
) -> Check:
    """Whether the runtime can mount the project, checked with `image`."""
    if project is None:
        return Check(name="mount", status=Status.SKIPPED, detail="not checked: not in a project")
    name = str(project)
    if not runtime.usable:
        return Check(name=name, status=Status.SKIPPED, detail="not checked: no container runtime")
    if image is None:
        return Check(
            name=name,
            status=Status.SKIPPED,
            detail="not checked: no pinned image is present to check it with",
        )
    try:
        await check_mount(cli, config, project, image)
    except RunnerError as error:
        return Check(name=name, status=Status.FAILED, detail=str(error))
    return Check(name=name, status=Status.OK, detail="the container runtime can mount it")
