"""Creating projects and investigations, with the config files they start with."""

import re
import shutil
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from vante.blackboard import Blackboard
from vante.config import (
    DEFAULT_CONCURRENCY_CONTAINERS,
    DEFAULT_CONCURRENCY_SPECIALISTS,
    DEFAULT_MAX_DEPTH,
    DIRECT,
    QUAD9_DOH,
)
from vante.project._layout import (
    CONFIG_NAME,
    INVESTIGATIONS_DIR,
    NOTES_DIR,
    REPORTS_DIR,
    ProjectError,
)
from vante.project._seeds import add_seeds, parse_seeds
from vante.store import ARTIFACTS_DIR, DATABASE_NAME, Actor, Lead, Store, StoredEntity, StoreError

MAX_NAME_LENGTH = 64
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

_THINKING_EXAMPLE = """\
# Reasoning effort by role: "off", "low", "medium" or "high". Other than "off", vante
# asks the provider for that reasoning_effort and shows any reasoning it returns. Not
# every endpoint honours it. The lead agent handles chat and report turns. The report
# role is reserved.
# [thinking]
# lead = "off"
# specialist = "off"
# report = "off"
"""

_PROJECT_CONFIG = f"""\
# vante project config: settings for every investigation in this project.
#
# Never put secrets here. API keys and credentials belong in the global config
# (~/.config/vante/config.toml), in VANTE_* environment variables or in the OS
# keychain, so this directory can be handed over safely. vante refuses to load
# a secret from this file.
#
# Settings left at their defaults are commented out.

# Specialists enabled for this project. Defaults to every built-in specialist.
# specialists = ["infra-mapper"]

# The auto-approve policy for new leads: "off" leaves every lead for you to
# approve; "passive" approves passive leads as soon as they are proposed; "on"
# approves every lead the investigation scope permits. An investigation's
# vante.toml can choose another. Active scope is enabled only per investigation.
# auto_approve = "off"

{_THINKING_EXAMPLE}
# How many hops from a seed the blackboard proposes leads on its own. Seeds
# are depth 0; the lead agent and you can still propose deeper leads.
# [blackboard]
# max_depth = {DEFAULT_MAX_DEPTH}

# Concurrency caps for the lead dispatcher and container adapter runs.
# [concurrency]
# specialists = {DEFAULT_CONCURRENCY_SPECIALISTS}
# containers = {DEFAULT_CONCURRENCY_CONTAINERS}

# The DNS-over-HTTPS resolver used for lookups.
# [dns]
# resolver = "{QUAD9_DOH}"

# The egress profile adapter runs take: "{DIRECT}", or the name of a profile
# defined under [egress.profiles.<name>] in the global config. An
# investigation's vante.toml can choose another.
# [egress]
# profile = "{DIRECT}"

# Per-adapter egress profiles, which beat every other choice. Pin an adapter
# that can't run behind a proxy to "{DIRECT}" here.
# [egress.adapters]
# subfinder = "{DIRECT}"

# Resource limits for one adapter's runs, overriding its manifest's defaults.
# The values below are examples; timeout is in seconds. An investigation's
# vante.toml can override them too.
# [adapters.subfinder.limits]
# memory = "512m"
# cpus = 1.0
# pids = 256
# tmpfs_size = "64m"
# timeout = 300
"""

_INVESTIGATION_CONFIG = f"""\
# vante investigation config for "{{name}}": settings for this investigation only,
# overriding the project's vante.toml.
#
# Never put secrets here; vante refuses to load a secret from this file.
#
# Settings left at the project's choice are commented out.

# The investigation scope: passive unless you explicitly permit active collection,
# which touches systems the subject owns. Only this file can permit it.
# allow_active = false

# The auto-approve policy for this investigation: "off", "passive" or "on". It
# never approves a lead outside the investigation scope.
# auto_approve = "off"

{_THINKING_EXAMPLE}
# The egress profile adapter runs take: "{DIRECT}", or the name of a profile
# defined under [egress.profiles.<name>] in the global config. The project's
# per-adapter choices under [egress.adapters] still win.
# [egress]
# profile = "{DIRECT}"

# Resource limits for one adapter's runs, overriding the project's and the
# manifest's. The values below are examples; timeout is in seconds.
# [adapters.subfinder.limits]
# memory = "512m"
# cpus = 1.0
# pids = 256
# tmpfs_size = "64m"
# timeout = 300
"""


def check_project_target(directory: Path) -> Path:
    """`directory` resolved, if `init_project` can create a project there; raises
    `ProjectError` if it isn't a directory or already holds a project config or store."""
    directory = directory.resolve()
    if directory.exists() and not directory.is_dir():
        raise ProjectError(f"{directory} is not a directory")
    for name in (CONFIG_NAME, DATABASE_NAME):
        if (directory / name).exists():
            raise ProjectError(f"{directory} already holds a project: {name} exists")
    return directory


async def init_project(directory: Path) -> Path:
    """Create a project in `directory`, creating the directory if needed, and return its path.

    Refuses if the directory already holds a project config or store.
    """
    directory = check_project_target(directory)
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / CONFIG_NAME
    try:
        config.write_text(_PROJECT_CONFIG, encoding="utf-8")
        (directory / ARTIFACTS_DIR).mkdir(exist_ok=True)
        async with await Store.open(directory):
            pass
    except BaseException:
        # Leave nothing that would make a retry see a project.
        for name in (CONFIG_NAME, DATABASE_NAME, f"{DATABASE_NAME}-wal", f"{DATABASE_NAME}-shm"):
            (directory / name).unlink(missing_ok=True)
        raise
    return directory


@dataclass(frozen=True, slots=True)
class NewInvestigation:
    """An investigation `new_investigation` created: its directory, seeds and purpose."""

    path: Path
    seeds: list[StoredEntity]
    purpose: str = ""
    proposals: list[Lead] = field(default_factory=list)
    """The leads the blackboard proposed for the seeds."""


async def new_investigation(
    project: Path,
    name: str,
    seeds: Sequence[str],
    *,
    purpose: str = "",
    blackboard: Callable[[], Awaitable[Blackboard]] | None = None,
) -> NewInvestigation:
    """Create an investigation in `project` with seeds written as `type:value` or entity IDs.

    Check syntax before loading the blackboard, which may query the container runtime.
    Resolve IDs inside the transaction that creates the investigation, records seed
    evidence and proposes leads. Invalid IDs leave no directory or store rows behind.
    Each new seed is eligible for proposals even if the project knows it (ADR-0027).
    """
    check_investigation_name(name)
    entities = parse_seeds(seeds)
    path = project / INVESTIGATIONS_DIR / name
    if path.exists():
        raise ProjectError(f"an investigation named {name!r} already exists: {path}")
    board = await blackboard() if blackboard is not None and entities else None
    async with await Store.open(project) as store:
        created = False
        proposals: list[Lead] = []
        try:
            async with store.write() as tx:
                try:
                    investigation = await tx.add_investigation(name, purpose=purpose)
                except StoreError as error:
                    raise ProjectError(str(error)) from None
                await tx.append_audit(
                    name,
                    actor=Actor.ANALYST,
                    action="investigation_created",
                    details={"purpose": investigation.purpose},
                )
                proposals = (await add_seeds(tx, name, entities, board)).proposals
                path.mkdir(parents=True)
                created = True
                _write_investigation_files(path, name)
        except BaseException:
            if created:
                shutil.rmtree(path, ignore_errors=True)
            raise
        return NewInvestigation(
            path, await store.seeds(name), purpose=investigation.purpose, proposals=proposals
        )


def check_investigation_name(name: str) -> None:
    """Refuse a name that isn't a slug: lowercase letters, digits and inner hyphens."""
    if not _SLUG.fullmatch(name) or len(name) > MAX_NAME_LENGTH:
        raise ProjectError(
            f"invalid investigation name {name!r}: use lowercase letters, digits and hyphens, "
            f"starting with a letter or digit, at most {MAX_NAME_LENGTH} characters"
        )


def _write_investigation_files(path: Path, name: str) -> None:
    (path / CONFIG_NAME).write_text(_INVESTIGATION_CONFIG.format(name=name), encoding="utf-8")
    (path / REPORTS_DIR).mkdir()
    (path / NOTES_DIR).mkdir()
