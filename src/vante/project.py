"""A project on disk: where its config, store, artifacts and investigations live (design §3).

```
<project>/
  vante.toml
  vante.db
  artifacts/
  investigations/<name>/
    vante.toml
    reports/
    notes/
```

This module owns that layout. The store owns what is inside `vante.db` and `artifacts/`,
and `vante.config` owns reading the `vante.toml` files.
"""

import re
import shutil
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from vante.blackboard import Blackboard
from vante.config import DEFAULT_MAX_DEPTH, DIRECT, QUAD9_DOH
from vante.schema import Entity, EntityType, InvalidIdentifierError, normalized_key
from vante.store import Actor, AnalystInput, Lead, Store, StoredEntity, StoreError
from vante.store.artifacts import DIRECTORY_NAME as ARTIFACTS_DIR
from vante.store.store import DATABASE_NAME

CONFIG_NAME = "vante.toml"
INVESTIGATIONS_DIR = "investigations"
REPORTS_DIR = "reports"
NOTES_DIR = "notes"

MAX_NAME_LENGTH = 64
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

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

# The auto-approve policy: "off" leaves every lead for you to approve;
# "passive" approves passive leads as soon as they are proposed. An
# investigation's vante.toml can choose another.
# auto_approve = "off"

# How many hops from a seed the blackboard proposes leads on its own. Seeds
# are depth 0; the lead agent and you can still propose deeper leads.
# [blackboard]
# max_depth = {DEFAULT_MAX_DEPTH}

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

# The auto-approve policy for this investigation: "off" or "passive".
# auto_approve = "off"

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


class ProjectError(Exception):
    """A project or investigation can't be created or found where it was asked for."""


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


async def choose_investigation(project: Path, cwd: Path, name: str | None) -> str:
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
        "choose one with --inv or run the command inside its directory"
    )


def investigation_containing(project: Path, cwd: Path) -> str | None:
    """The name of the investigation directory `cwd` is in or under, if any."""
    try:
        parts = cwd.resolve().relative_to(project / INVESTIGATIONS_DIR).parts
    except ValueError:
        return None
    return parts[0] if parts else None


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
    """Create an investigation in `project` with seeds written as `type:value`.

    The name and every seed are checked before anything is created, so a bad
    one leaves no directory or store rows behind. Each seed is stored as an
    entity resting on an analyst input, linked to the investigation, and
    recorded in the audit log alongside the investigation's creation and purpose.
    `blackboard`, if given, loads the blackboard that proposes leads for the seeds
    in the same transaction, even for seeds the project already knew (ADR-0027). It
    is called only once the name and seeds are valid and the investigation doesn't
    exist yet, since loading it may ask the container runtime, and only if there are
    seeds.
    """
    check_investigation_name(name)
    entities = parse_seeds(seeds)
    path = project / INVESTIGATIONS_DIR / name
    if path.exists():
        raise ProjectError(f"an investigation named {name!r} already exists: {path}")
    board = await blackboard() if blackboard is not None and entities else None
    async with await Store.open(project) as store:
        created = False
        added: list[StoredEntity] = []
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
                for text, entity in entities:
                    evidence = await tx.record_evidence(
                        AnalystInput(name, f"the analyst gave {text} as a seed")
                    )
                    stored = await tx.upsert_entity(entity, evidence=evidence)
                    if not await tx.add_seed(name, stored.id):
                        continue
                    added.append(stored)
                    await tx.append_audit(
                        name,
                        actor=Actor.ANALYST,
                        action="seed_added",
                        subject=stored.id,
                        details={
                            "seed": text,
                            "type": stored.type.value,
                            "value": stored.value,
                        },
                    )
                if board is not None:
                    proposals = await board.propose_for_seeds(tx, name, added)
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


def parse_seeds(seeds: Sequence[str]) -> list[tuple[str, Entity]]:
    """Parse seeds written as `type:value`, each with the text it came from.

    Raises `ProjectError` listing every seed that isn't valid.
    """
    parsed: list[tuple[str, Entity]] = []
    problems: list[str] = []
    for text in seeds:
        try:
            parsed.append((text, parse_seed(text)))
        except ProjectError as error:
            problems.append(str(error))
    if problems:
        raise ProjectError("\n".join(problems))
    return parsed


def parse_seed(text: str) -> Entity:
    """Parse one seed, `type:value`, split at the first colon: `account:github:12345` works.

    A hard identifier must be valid for its type. Raises `ProjectError` if the seed isn't valid.
    """
    type_name, colon, value = text.partition(":")
    type_name, value = type_name.strip(), value.strip()
    if not colon or not type_name or not value:
        raise ProjectError(f"invalid seed {text!r}: write it as type:value, e.g. domain:acme.com")
    try:
        entity_type = EntityType(type_name)
    except ValueError:
        types = ", ".join(t.value for t in EntityType)
        raise ProjectError(
            f"invalid seed {text!r}: unknown entity type {type_name!r}; use one of {types}"
        ) from None
    try:
        normalized_key(entity_type, value)
    except InvalidIdentifierError as error:
        raise ProjectError(f"invalid seed {text!r}: {error}") from None
    return Entity(type=entity_type, value=value)


def _write_investigation_files(path: Path, name: str) -> None:
    (path / CONFIG_NAME).write_text(_INVESTIGATION_CONFIG.format(name=name), encoding="utf-8")
    (path / REPORTS_DIR).mkdir()
    (path / NOTES_DIR).mkdir()
