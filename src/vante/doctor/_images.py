"""Whether the pinned images are present by their digest."""

from collections.abc import Mapping

from vante.adapters.images import PinnedImage
from vante.adapters.registry import EGRESS_FORWARDER, ContainerAdapter, Registry
from vante.container_runner import ContainerCli
from vante.doctor._checks import Check, Status
from vante.doctor._runtime import Runtime
from vante.egress import Egress


async def image_checks(
    cli: ContainerCli, registry: Registry, egress: Mapping[str, Egress], runtime: Runtime
) -> tuple[Check, ...]:
    """Every pinned image, by name; `egress` is the route of each adapter."""
    if not runtime.usable:
        return tuple(
            Check(name=name, status=Status.SKIPPED, detail="not checked: no container runtime")
            for name in sorted(registry.images)
        )
    proxied = any(
        isinstance(adapter, ContainerAdapter) and egress[adapter.name].proxy is not None
        for adapter in registry
    )
    return tuple(
        [
            await _image_check(cli, name, image, needed=name != EGRESS_FORWARDER or proxied)
            for name, image in sorted(registry.images.items())
        ]
    )


async def _image_check(cli: ContainerCli, name: str, image: PinnedImage, *, needed: bool) -> Check:
    """Whether the pinned image is present by its digest; `needed` says whether anything
    selected needs it.

    vante only ever uses an image by its digest, so the only way to have it "with another
    digest" is the pin's tag naming another image locally: pulled by tag after the tag moved,
    or built locally. Neither is the pinned image, so vante can't run it.
    """
    if await cli.has_image(image.by_digest):
        return Check(name=name, status=Status.OK, detail="present")
    tag = f"{image.repository}:{image.tag}"
    if await cli.has_image(tag):
        problem = f"digest mismatch: {tag} is present, but not as the pinned {image.digest}"
    else:
        problem = "missing"
    pull = f"run `vante tools pull {name}`"
    if needed:
        return Check(name=name, status=Status.FAILED, detail=f"{problem}; {pull}")
    return Check(
        name=name,
        status=Status.WARNING,
        detail=f"{problem}; only proxied container runs need it; {pull}",
    )
