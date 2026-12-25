"""The project lock: one writer, and readers beside it (ADR-0004)."""

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

from vante.project import (
    LOCK_NAME,
    ProjectLockedError,
    init_project,
    new_investigation,
    project_lock,
)
from vante.store import Store

pytestmark = pytest.mark.usefixtures("registry_specialists")


def _hold_lock_in_subprocess(project: Path) -> subprocess.Popen[str]:
    """Start a child process holding `project_lock(project)` until stdin closes."""
    script = (
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from vante.project import project_lock\n"
        "async def main():\n"
        "    async with project_lock(Path(sys.argv[1])):\n"
        "        print('LOCKED', flush=True)\n"
        "        await asyncio.to_thread(sys.stdin.read)\n"
        "asyncio.run(main())\n"
    )
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter on our own script
        [sys.executable, "-c", script, str(project)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line.strip() == "LOCKED", (
        f"lock holder did not acquire lock: stdout={line!r} "
        f"stderr={proc.stderr.read() if proc.stderr else ''!r}"
    )
    return proc


async def test_second_writer_fails_immediately_with_holder_pid_and_preserves_lock_file(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    holder = _hold_lock_in_subprocess(project)
    try:
        with pytest.raises(
            ProjectLockedError,
            match=rf"^the project is open in another session \(pid {holder.pid}\)$",
        ) as exc_info:
            async with project_lock(project):
                pass
        assert exc_info.value.pid == holder.pid
        # A contending writer must never wipe the first writer's PID before failing.
        assert (project / LOCK_NAME).read_text(encoding="ascii").strip() == str(holder.pid)
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=5)
        assert holder.returncode == 0

    # Once the holder exits, a new writer acquires the lock cleanly.
    async with project_lock(project) as lock:
        assert lock.pid == os.getpid()
        assert (project / LOCK_NAME).read_text(encoding="ascii").strip() == str(os.getpid())


async def test_contending_lock_falls_back_cleanly_when_pid_cannot_be_read(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    lock_file = project / LOCK_NAME
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(
            ProjectLockedError, match=r"^the project is open in another session$"
        ) as exc_info:
            async with project_lock(project):
                pass
        assert exc_info.value.pid is None
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


async def test_lock_is_released_when_body_raises(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    with pytest.raises(RuntimeError, match="boom"):
        async with project_lock(project):
            raise RuntimeError("boom")

    async with project_lock(project) as lock:
        assert lock.pid == os.getpid()


async def test_reader_works_while_writer_holds_the_project_lock(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "acme", ["domain:example.com"])

    holder = _hold_lock_in_subprocess(project)
    try:
        async with await Store.open(project) as store:
            snapshot = await store.snapshot()
        assert [inv.name for inv in snapshot.investigations] == ["acme"]
        assert [e.value for e in snapshot.entities] == ["example.com"]
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=5)
        assert holder.returncode == 0


def test_cli_writing_commands_fail_when_locked_while_readers_still_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    import httpx2
    from cli_support import replace_dependencies, runner
    from fake_containers import FakeContainerCli
    from fake_dns import RESOLVER, replay_fixtures

    from vante.cli import app

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    replace_dependencies(
        monkeypatch, transport=httpx2.MockTransport(replay_fixtures), containers=FakeContainerCli()
    )

    project = asyncio.run(init_project(tmp_path / "case"))
    asyncio.run(new_investigation(project, "acme", ["domain:example.com"]))
    monkeypatch.chdir(project)

    holder = _hold_lock_in_subprocess(project)
    try:
        expected_error = f"error: the project is open in another session (pid {holder.pid})\n"

        inv_result = runner.invoke(app, ["inv", "new", "beta", "--seed", "domain:beta.test"])
        assert inv_result.exit_code == 1
        assert inv_result.stderr == expected_error

        dev_result = runner.invoke(app, ["dev", "run", "dns", "e1"])
        assert dev_result.exit_code == 1
        assert dev_result.stderr == expected_error

        # Read-only commands do not take the project lock and keep working.
        for args in (
            ["export"],
            ["ls"],
            ["ls", "inv"],
            ["graph"],
            ["dev", "specialists"],
        ):
            read_result = runner.invoke(app, args)
            assert read_result.exit_code == 0, f"{args!r} failed: {read_result.output}"
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=5)
        assert holder.returncode == 0


async def test_nested_lock_in_same_process_fails_with_own_pid(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    async with project_lock(project):
        with pytest.raises(
            ProjectLockedError,
            match=rf"^the project is open in another session \(pid {os.getpid()}\)$",
        ) as exc_info:
            async with project_lock(project):
                pass
        assert exc_info.value.pid == os.getpid()


async def test_project_lock_refuses_missing_directory(tmp_path: Path) -> None:
    from vante.project import ProjectError

    with pytest.raises(ProjectError, match="not a project directory"):
        async with project_lock(tmp_path / "missing"):
            pass
