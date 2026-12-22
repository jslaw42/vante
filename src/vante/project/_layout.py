"""Where a project keeps its files, and finding the project or investigation to work on."""

from pathlib import Path

from vante.errors import VanteError
from vante.store import DATABASE_NAME, Store

CONFIG_NAME = "vante.toml"
CHECKPOINTS_NAME = "checkpoints.db"
LOCK_NAME = ".vante.lock"
INVESTIGATIONS_DIR = "investigations"
REPORTS_DIR = "reports"
NOTES_DIR = "notes"


class ProjectError(VanteError):
    """A project or investigation can't be created or found where it was asked for."""


def find_project(start: Path) -> Path:
    """The project `start` is in: the nearest directory, from `start` upwards, that is a project.

    A project directory holds both a vante.toml and a vante.db. An investigation
    directory has a vante.toml of its own but no database, so it is skipped.
    """
    start = start.resolve()
    for directory in (start, *start.parents):
        if (directory / CONFIG_NAME).is_file() and (directory / DATABASE_NAME).is_file():
            return directory
    raise ProjectError(
        f"no vante project in {start} or any parent directory; create one with `vante init`"
    )


async def choose_investigation(
    project: Path,
    cwd: Path,
    name: str | None,
    *,
    usage_hint: str = "choose one with --inv",
) -> str:
    """The investigation a command run in `cwd` is about.

    It is `name` if given, else the investigation whose directory `cwd` is in,
    else the project's only investigation. Raises `ProjectError` if that
    investigation doesn't exist or there is no single one to choose.
    """
    async with await Store.open(project) as store:
        names = [investigation.name for investigation in await store.investigations()]
    if name is not None:
        if name not in names:
            raise ProjectError(
                f"no investigation named {name!r} in this project; "
                f"create it with `vante inv new {name}`"
            )
        return name
    inside = investigation_containing(project, cwd)
    if inside in names:
        return inside
    if len(names) == 1:
        return names[0]
    if not names:
        raise ProjectError(
            "this project has no investigations; create one with "
            "`vante inv new <name> --seed type:value`"
        )
    raise ProjectError(
        f"this project has several investigations ({', '.join(names)}); "
        f"{usage_hint} or run the command inside its directory"
    )


def investigation_containing(project: Path, cwd: Path) -> str | None:
    """The name of the investigation directory `cwd` is in or under, if any."""
    try:
        parts = cwd.resolve().relative_to(project / INVESTIGATIONS_DIR).parts
    except ValueError:
        return None
    return parts[0] if parts else None
