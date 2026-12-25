"""Run directories: where a container writes its captures, until ingest has stored them."""

import os
import shutil
import stat
from pathlib import Path

from vante.store import ARTIFACTS_DIR

RUNS_DIR = Path(ARTIFACTS_DIR) / ".runs"
"""Where run directories are made, relative to the project."""


def make_run_directory(project: Path, token: str) -> Path:
    """Create the directory of the run `token`, which only the analyst can read."""
    run_dir = project.resolve() / RUNS_DIR / token
    run_dir.mkdir(parents=True, mode=0o700)
    return run_dir


def _runs_directory(project: Path) -> Path | None:
    """`<project>/artifacts/.runs` if it is a real directory under a real `artifacts/` directory.

    Refuses to follow a symlinked `artifacts` or `.runs` directory so cleanup and inspection
    never touch anything outside the project.
    """
    artifacts_dir = project / ARTIFACTS_DIR
    if artifacts_dir.is_symlink() or not artifacts_dir.is_dir():
        return None
    runs_dir = project / RUNS_DIR
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        return None
    return runs_dir


def leftover_run_directories(project: Path) -> tuple[str, ...]:
    """Sorted names of leftover entries under `<project>/artifacts/.runs/`, read-only."""
    runs_dir = _runs_directory(project)
    if runs_dir is None:
        return ()
    with os.scandir(runs_dir) as entries:
        return tuple(sorted(entry.name for entry in entries))


def remove_leftover_run_directories(project: Path) -> tuple[str, ...]:
    """Remove every leftover entry under `<project>/artifacts/.runs/` without following symlinks.

    Returns the sorted names of the entries removed; leaves `<project>/artifacts/.runs/` itself
    in place.
    """
    runs_dir = _runs_directory(project)
    if runs_dir is None:
        return ()
    with os.scandir(runs_dir) as entries:
        found = sorted(entries, key=lambda entry: entry.name)
    removed: list[str] = []
    for entry in found:
        path = Path(entry.path)
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            path.unlink()
        else:
            remove_run_directory(path)
        removed.append(entry.name)
    return tuple(removed)


def remove_run_directory(run_dir: Path) -> None:
    """Remove the run directory, even if the container left directories unreadable or read-only."""
    if run_dir.is_symlink():
        run_dir.unlink()
        return
    if not run_dir.exists():
        return
    # Restore owner rwx top-down on `run_dir` and every real subdirectory inside it without
    # following symlinks, and never touch files, symlinks, or `run_dir.parent`. Once every
    # directory in the tree is readable and writable, `shutil.rmtree` removes everything in
    # one pass (including read-only files and symlinks).
    stack = [run_dir]
    while stack:
        directory = stack.pop()
        os.chmod(directory, stat.S_IRWXU)
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
    shutil.rmtree(run_dir)
