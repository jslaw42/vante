"""The project lock, and recovering what a crashed writer left behind (ADR-0004)."""

import asyncio
import errno
import fcntl
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from vante.container_runner import remove_leftover_run_directories
from vante.project._layout import CHECKPOINTS_NAME, LOCK_NAME, ProjectError
from vante.store import DATABASE_NAME, Actor, Lead, LeadState, LeadTransition, Store, checkpoint_wal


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
                        LeadTransition(
                            LeadState.APPROVED,
                            Actor.SYSTEM,
                            details={"reason": "recovered"},
                        ),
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
