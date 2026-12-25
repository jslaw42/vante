"""The config that applies to a command, and what the specialists can do under it."""

from pathlib import Path

from vante.adapters.registry import Registry
from vante.blackboard import Blackboard
from vante.cli._dependencies import Dependencies
from vante.config import Config, load_config, setting_source
from vante.project import INVESTIGATIONS_DIR, ProjectError, find_project, investigation_containing
from vante.specialists import (
    AdapterEnvironment,
    SpecialistCapabilities,
    load_specialists,
    specialist_capabilities,
)


def config_dirs() -> tuple[Path | None, Path | None]:
    """The project and investigation directories whose config applies here, if any: the
    project the current directory is in, and the investigation directory it is in."""
    cwd = Path.cwd()
    try:
        project = find_project(cwd)
    except ProjectError:
        return None, None
    investigation = investigation_containing(project, cwd)
    if investigation is None:
        return project, None
    return project, project / INVESTIGATIONS_DIR / investigation


def current_config() -> Config:
    """The config that applies in the current directory."""
    project, investigation = config_dirs()
    return load_config(project_dir=project, investigation_dir=investigation)


async def load_capabilities(
    dependencies: Dependencies,
    registry: Registry,
    project: Path | None,
    investigation_dir: Path | None,
) -> tuple[Config, tuple[SpecialistCapabilities, ...]]:
    """The config of `project` and `investigation_dir` (each optional), and every specialist's
    capabilities under it, asking the configured container CLI."""
    config = load_config(project_dir=project, investigation_dir=investigation_dir)
    found = await specialist_capabilities(
        AdapterEnvironment(config, registry, dependencies.containers_for(config)),
        specialists=load_specialists(dependencies.specialists_dir, registry),
        source=lambda key: setting_source(
            key, project_dir=project, investigation_dir=investigation_dir
        ),
    )
    return config, found


async def load_blackboard(
    dependencies: Dependencies,
    registry: Registry,
    project: Path,
    investigation_dir: Path | None,
) -> Blackboard:
    """The blackboard under the config of `project` and, if given, an investigation in it."""
    config, found = await load_capabilities(dependencies, registry, project, investigation_dir)
    return Blackboard.from_config(config, found)
