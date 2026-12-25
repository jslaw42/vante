"""Removing the containers and networks of a run, and those an earlier run left behind.

Each run starts by removing the labelled containers and networks whose lease is past: leftovers
of a run that vante couldn't clean up after, because it was killed, say.
"""

import asyncio
import contextlib
import time
from dataclasses import dataclass
from enum import StrEnum

from vante.adapters.base import RunnerError
from vante.container_runner._client import ContainerCli
from vante.container_runner._interrupts import uninterruptible

_CLEANUP_DEADLINE = 30.0
"""Seconds removing stale leftovers, or a run's forwarder and network, may take."""


async def tear_down(cli: ContainerCli, network: str | None, containers: list[str]) -> None:
    """Remove a run's containers and network, within a deadline, finishing before re-raising
    a cancellation or interrupt. Failures are left for the next run's stale cleanup: the lease
    labels say when they are stale."""

    async def remove() -> None:
        with contextlib.suppress(TimeoutError, RunnerError):
            async with asyncio.timeout(_CLEANUP_DEADLINE):
                await cli.call(["rm", "-f", *containers])
                if network is not None:
                    await cli.call(["network", "rm", network])

    await uninterruptible(remove())


async def try_remove_stale(cli: ContainerCli) -> None:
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
