"""A project on disk: config, store, checkpoints, lock, artifacts and investigations (design §3).

```
<project>/
  vante.toml
  vante.db
  checkpoints.db
  .vante.lock
  artifacts/
  investigations/<name>/
    vante.toml
    reports/
    notes/
```

This module owns that layout and the exclusive lock that serializes writing commands. The store
owns what is inside `vante.db` and `artifacts/`, `vante.agents` owns `checkpoints.db`, and
`vante.config` owns reading the `vante.toml` files.
"""

import asyncio
import errno
import fcntl
import os
import re
import shutil
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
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
from vante.container_runner import remove_leftover_run_directories
from vante.errors import VanteError
from vante.schema import (
    Entity,
    EntityType,
    IdKind,
    InvalidIdentifierError,
    InvalidVanteIdError,
    VanteId,
    normalized_key,
    parse_id,
)
from vante.store import (
    Actor,
    ClaimStatus,
    Lead,
    LeadState,
    Store,
    StoredEntity,
    StoreError,
    Transaction,
)
from vante.store._db import checkpoint_wal
from vante.store.artifacts import DIRECTORY_NAME as ARTIFACTS_DIR
from vante.store.store import DATABASE_NAME

CONFIG_NAME = "vante.toml"
CHECKPOINTS_NAME = "checkpoints.db"
LOCK_NAME = ".vante.lock"
INVESTIGATIONS_DIR = "investigations"
REPORTS_DIR = "reports"
NOTES_DIR = "notes"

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


class ProjectError(VanteError):
    """A project or investigation can't be created or found where it was asked for."""


class ProjectLockedError(ProjectError):
    """Another writing command holds the project's `.vante.lock` (ADR-0004)."""

    def __init__(self, pid: int | None = None) -> None:
        self.pid = pid
        message = (
            f"the project is open in another session (pid {pid})"
            if pid is not None
            else "the project is open in another session"
        )
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ProjectLock:
    """An exclusive lock held on a project by one writing command (ADR-0004)."""

    project: Path
    path: Path
    pid: int
    recovered_leads: tuple[Lead, ...] = ()
    removed_run_dirs: tuple[str, ...] = ()


@asynccontextmanager
async def project_lock(project: Path) -> AsyncGenerator[ProjectLock]:
    """Hold an exclusive non-blocking lock on `<project>/.vante.lock` (ADR-0004).

    Raises `ProjectLockedError` at once if another writer holds the lock, naming its PID.
    On acquiring the lock, any leads still in `running` state transition back to `approved`
    and any leftover run directories under `artifacts/.runs/` are removed, each with a
    `system` audit entry. On release, checkpoints and truncates the write-ahead logs of
    `vante.db` and (if present) `checkpoints.db`.
    """
    project = project.resolve()
    if not project.is_dir():
        raise ProjectError(f"not a project directory: {project}")
    lock_path = project / LOCK_NAME
    fd = _acquire_lock_fd(lock_path)
    try:
        pid = os.getpid()
        _write_pid(fd, pid)
        recovered, removed_run_dirs = await _recover_project(project)
    except BaseException:
        _release_lock_fd(fd)
        raise
    try:
        yield ProjectLock(
            project=project,
            path=lock_path,
            pid=pid,
            recovered_leads=recovered,
            removed_run_dirs=removed_run_dirs,
        )
    finally:
        try:
            _checkpoint_project_databases(project)
        finally:
            _release_lock_fd(fd)


def _checkpoint_project_databases(project: Path) -> None:
    """Truncate the WAL of `vante.db` and (if it exists) `checkpoints.db` (ADR-0004)."""
    try:
        checkpoint_wal(project / DATABASE_NAME)
    finally:
        checkpoint_wal(project / CHECKPOINTS_NAME)


async def _recover_project(project: Path) -> tuple[tuple[Lead, ...], tuple[str, ...]]:
    """Recover crash leftovers on acquiring the lock: running leads and `artifacts/.runs/*`."""
    if not (project / DATABASE_NAME).is_file():
        removed = await asyncio.to_thread(remove_leftover_run_directories, project)
        return (), removed
    async with await Store.open(project) as store:
        running: list[Lead] = []
        for investigation in await store.investigations():
            running.extend(await store.list_leads(investigation.name, state=LeadState.RUNNING))
        removed = await asyncio.to_thread(remove_leftover_run_directories, project)
        if not running and not removed:
            return (), ()
        recovered: list[Lead] = []
        async with store.write() as tx:
            for lead in running:
                recovered.append(
                    await tx.transition_lead(
                        lead.id,
                        LeadState.APPROVED,
                        actor=Actor.SYSTEM,
                        details={"reason": "recovered"},
                    )
                )
            if removed:
                await tx.append_audit(
                    None,
                    actor=Actor.SYSTEM,
                    action="run_directories_removed",
                    details={"count": len(removed), "directories": list(removed)},
                )
        return tuple(recovered), removed


def _acquire_lock_fd(lock_path: Path) -> int:
    # Open without O_TRUNC so a contending writer never wipes the holder's PID before failing.
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            pid = _read_pid(fd)
            os.close(fd)
            raise ProjectLockedError(pid) from None
        os.close(fd)
        raise
    return fd


def _read_pid(fd: int) -> int | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        text = os.read(fd, 64).decode("ascii", errors="ignore").strip()
    except OSError:
        return None
    if text.isdigit():
        pid = int(text)
        return pid if pid > 0 else None
    return None


def _write_pid(fd: int, pid: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    data = f"{pid}\n".encode("ascii")
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.write(fd, view[written:])
    os.fsync(fd)


def _release_lock_fd(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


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


type SeedTarget = Entity | VanteId
"""What a seed names: a typed entity, or an existing entity by its ID."""


def parse_seeds(seeds: Sequence[str]) -> list[tuple[str, SeedTarget]]:
    """Parse seeds written as `type:value` or as an entity ID, each with the text it came from.

    Raises `ProjectError` listing every seed that isn't valid.
    """
    parsed: list[tuple[str, SeedTarget]] = []
    problems: list[str] = []
    for text in seeds:
        try:
            parsed.append((text, parse_seed(text)))
        except ProjectError as error:
            problems.append(str(error))
    if problems:
        raise ProjectError("\n".join(problems))
    return parsed


def parse_seed(text: str) -> SeedTarget:
    """Parse one seed: an entity ID such as `e42`, or `type:value` split at the first colon,
    so `account:github:12345` works.

    A hard identifier must be valid for its type. A claim ID parses, so that `add_seeds`
    can say what to seed instead. Raises `ProjectError` if the seed isn't valid.
    """
    type_name, colon, value = text.partition(":")
    type_name, value = type_name.strip(), value.strip()
    if not colon:
        try:
            return parse_id(type_name, IdKind.ENTITY, IdKind.CLAIM)
        except InvalidVanteIdError as error:
            if error.found is not None:
                raise ProjectError(
                    f"invalid seed {text!r}: {error.found} is not an entity ID"
                ) from None
    if not colon or not type_name or not value:
        raise ProjectError(
            f"invalid seed {text!r}: write it as type:value, e.g. domain:acme.com, "
            "or as an entity ID, e.g. e42"
        )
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


@dataclass(frozen=True, slots=True)
class SeedsAdded:
    """What `add_seeds` did."""

    added: list[StoredEntity]
    """The seeds new to the investigation, in the order given."""
    repeated: list[StoredEntity]
    """The seeds the investigation already had, so nothing was written for them."""
    proposals: list[Lead]
    """The leads the blackboard proposed for the added seeds."""


async def add_seeds(
    tx: Transaction,
    investigation: str,
    seeds: Sequence[tuple[str, SeedTarget]],
    blackboard: Blackboard | None,
) -> SeedsAdded:
    """Add parsed seeds to `investigation` in `tx`, as `inv new --seed` and `/seed` do.

    Each new seed rests on new analyst input and gets an audit entry; `blackboard`, if
    given, proposes depth-zero leads for the new ones, even if the project already knew
    them (ADR-0027). A seed the investigation already has, even under an ID merged away
    since, writes nothing. A claim ID is refused with what to seed instead, and an unknown
    entity ID is refused; either raises `ProjectError` so the caller's transaction rolls
    back.
    """
    added: list[StoredEntity] = []
    repeated: list[StoredEntity] = []
    for text, target in seeds:
        if isinstance(target, VanteId) and target.kind is IdKind.CLAIM:
            raise ProjectError(await _claim_seed_refusal(tx, target))
        try:
            addition = await tx.seed(
                investigation, target, description=f"the analyst gave {text} as a seed"
            )
        except StoreError as error:
            raise ProjectError(f"invalid seed {text!r}: {error}") from None
        if not addition.added:
            repeated.append(addition.entity)
            continue
        stored = addition.entity
        added.append(stored)
        await tx.append_audit(
            investigation,
            actor=Actor.ANALYST,
            action="seed_added",
            subject=stored.id,
            details={"seed": text, "type": stored.type.value, "value": stored.value},
        )
    proposals = (
        await blackboard.propose_for_seeds(tx, investigation, added)
        if blackboard is not None and added
        else []
    )
    return SeedsAdded(added, repeated, proposals)


async def _claim_seed_refusal(tx: Transaction, claim_id: VanteId) -> str:
    """Why a claim can't be a seed, and what to seed instead (ADR-0027)."""
    try:
        claim = await tx.get_claim(claim_id)
    except StoreError as error:
        return f"invalid seed {str(claim_id)!r}: {error}"
    if claim.status is ClaimStatus.PROPOSED:
        return f"{claim.id} is still proposed; confirm it, then seed the entity it establishes"
    if claim.status is ClaimStatus.REJECTED:
        return f"{claim.id} was rejected; only a confirmed entity can be a seed"
    if isinstance(claim.fact, VanteId):
        return f"{claim.id} was confirmed as {claim.fact}; seed {claim.fact}"
    return f"{claim.id} confirmed a relation; only an entity can be a seed"


def _write_investigation_files(path: Path, name: str) -> None:
    (path / CONFIG_NAME).write_text(_INVESTIGATION_CONFIG.format(name=name), encoding="utf-8")
    (path / REPORTS_DIR).mkdir()
    (path / NOTES_DIR).mkdir()
