"""What earlier runs left behind: removed when stale, reported otherwise."""

import asyncio
from pathlib import Path

from vante.adapters.base import RunnerError
from vante.container_runner import (
    ContainerCli,
    LeftoverState,
    leftover_run_directories,
    remove_stale,
)
from vante.doctor._checks import Check, Status

_CLEANUP_DEADLINE = 30.0
"""Seconds listing and removing stale leftovers may take."""

_LEFTOVERS = {
    LeftoverState.REMOVED: (Status.OK, "removed: its lease ran out"),
    LeftoverState.NOT_REMOVED: (
        Status.WARNING,
        "its lease ran out, but vante couldn't remove it; the next run tries again",
    ),
    LeftoverState.UNLEASED: (
        Status.WARNING,
        "left alone: it has no lease vante can read, so another vante may still be using it; "
        "remove it yourself if none is running",
    ),
    LeftoverState.LIVE: (
        Status.OK,
        "left alone: its lease hasn't run out, so a run may still use it",
    ),
}

_LEFTOVER_RUN_DIR_DETAIL = (
    "left alone under artifacts/.runs: a live run may still use it, or a killed run left "
    "it behind; the next writing command removes it"
)


async def leftover_checks(
    cli: ContainerCli, project: Path | None, *, runtime_usable: bool
) -> tuple[Check, ...]:
    """Remove stale container/network leftovers and report leftover run directories read-only."""
    checks: list[Check] = []
    if runtime_usable:
        try:
            async with asyncio.timeout(_CLEANUP_DEADLINE):
                found = await remove_stale(cli)
        except TimeoutError:
            checks.append(
                Check(
                    name="leftovers",
                    status=Status.WARNING,
                    detail=f"not checked: listing them took longer than {_CLEANUP_DEADLINE:g} s",
                )
            )
        except RunnerError as error:
            checks.append(
                Check(name="leftovers", status=Status.WARNING, detail=f"not checked: {error}")
            )
        else:
            checks.extend(
                Check(name=f"{leftover.kind} {leftover.name}", status=status, detail=detail)
                for leftover in found
                for status, detail in [_LEFTOVERS[leftover.state]]
            )
    if project is not None:
        checks.extend(await asyncio.to_thread(_run_directory_leftovers, project))
    if not checks and runtime_usable:
        return (Check(name="leftovers", status=Status.OK, detail="none"),)
    return tuple(checks)


def _run_directory_leftovers(project: Path) -> list[Check]:
    """Read-only checks for leftover entries under `<project>/artifacts/.runs/`."""
    try:
        names = leftover_run_directories(project)
    except OSError as error:
        return [
            Check(name="run directories", status=Status.WARNING, detail=f"not checked: {error}")
        ]
    return [
        Check(name=f"run directory {name}", status=Status.WARNING, detail=_LEFTOVER_RUN_DIR_DETAIL)
        for name in names
    ]
