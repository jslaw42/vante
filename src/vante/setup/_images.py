"""Setup's image step: pull the pinned images that aren't pulled yet."""

import asyncio
from collections.abc import Mapping, Sequence

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage, download_size
from vante.adapters.registry import Registry
from vante.config import Config
from vante.container_runner import ContainerCli, PullError
from vante.doctor import Check, Runtime, Status
from vante.setup._prompter import Prompter
from vante.tools import format_size, pull_image, pull_plan

_TITLE = "Images"


def skip_images(prompter: Prompter) -> None:
    """Say that ``--minimal`` leaves the images for later."""
    detail = "skipped (--minimal); `vante tools pull` pulls them when you want them"
    prompter.report(_TITLE, [Check(name="images", status=Status.SKIPPED, detail=detail)])


def pull_missing_images(
    prompter: Prompter,
    registry: Registry,
    containers: ContainerCli,
    config: Config,
    runtime: Runtime,
) -> bool:
    """Pull every pinned image that isn't pulled yet, after showing how much that downloads."""
    if not runtime.usable:
        detail = "not pulled: no usable container runtime"
        prompter.report(_TITLE, [Check(name="images", status=Status.SKIPPED, detail=detail)])
        return False
    pinned = pull_plan(registry).images
    try:
        not_pulled = asyncio.run(_not_pulled(containers, pinned))
    except RunnerError as error:
        prompter.report(_TITLE, [Check(name="images", status=Status.FAILED, detail=str(error))])
        return False
    if not not_pulled:
        detail = f"all {_count(len(pinned), 'pinned image')} are pulled"
        prompter.report(_TITLE, [Check(name="images", status=Status.OK, detail=detail)])
        return True
    prompter.report(_TITLE, [])
    machine = _machine(config.container.platform)
    sizes = {name: download_size(image, machine=machine) for name, image in not_pulled}
    width = max(len(name) for name in sizes)
    for name, size in sizes.items():
        prompter.say(f"  {name:<{width}}  {'size unknown' if size is None else format_size(size)}")
    prompter.say(f"  {_total(sizes)}")
    if not prompter.confirm(f"Pull {'it' if len(not_pulled) == 1 else 'them'} now?"):
        detail = "not pulled; `vante tools pull` pulls them when you want them"
        prompter.report(None, [Check(name="images", status=Status.WARNING, detail=detail)])
        return True
    failed = []
    for name, image in not_pulled:
        try:
            asyncio.run(
                pull_image(
                    containers,
                    image,
                    platform=config.container.platform,
                    pulling=lambda name=name, image=image: prompter.say(
                        f"{name}: pulling {image.by_digest}"
                    ),
                    progress=lambda line: prompter.say(f"  {line}"),
                )
            )
        except (PullError, RunnerError) as error:
            failed.append(f"{name}: {error}")
    if failed:
        detail = f"couldn't pull {'; '.join(failed)}; run `vante tools pull` to try again"
        prompter.report(None, [Check(name="images", status=Status.FAILED, detail=detail)])
        return False
    detail = f"pulled {_count(len(not_pulled), 'image')}"
    prompter.report(None, [Check(name="images", status=Status.OK, detail=detail)])
    return True


def _machine(platform: str | None) -> str | None:
    """The architecture in a ``--platform`` such as ``linux/arm64``; `None` for the host's."""
    if platform is None:
        return None
    parts = platform.split("/")
    return parts[1] if len(parts) > 1 else parts[0]


async def _not_pulled(
    containers: ContainerCli, images: Sequence[tuple[str, PinnedImage]]
) -> list[tuple[str, PinnedImage]]:
    return [
        (name, image) for name, image in images if not await containers.has_image(image.by_digest)
    ]


def _total(sizes: Mapping[str, int | None]) -> str:
    known = sum(size for size in sizes.values() if size is not None)
    unknown = [name for name, size in sizes.items() if size is None]
    total = f"{_count(len(sizes), 'image')} to pull, {format_size(known)} to download"
    if unknown:
        total += f" plus {', '.join(unknown)}, whose size is unknown"
    return total


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"
