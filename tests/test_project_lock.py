"""Project lock, crash recovery of running leads, and WAL checkpointing (ADR-0004)."""

import fcntl
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from vante.adapters.registry import Registry, load_registry
from vante.project import (
    LOCK_NAME,
    ProjectLockedError,
    init_project,
    new_investigation,
    project_lock,
)
from vante.store import Actor, LeadState, Store, StoreVersionError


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


async def test_running_leads_across_investigations_recover_to_approved_with_system_audit(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    first = await new_investigation(project, "acme", ["domain:example.com"])
    second = await new_investigation(project, "beta", ["email:jane@example.com"])

    async with await Store.open(project) as store, store.write() as tx:
        running_acme = await tx.create_lead(
            "acme",
            specialist="infra-mapper",
            subjects=[first.seeds[0].id],
            rationale="Map domain",
            proposed_by=Actor.ANALYST,
        )
        await tx.transition_lead(running_acme.id, LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(running_acme.id, LeadState.RUNNING, actor=Actor.SYSTEM)

        untouched_proposed = await tx.create_lead(
            "acme",
            specialist="web-researcher",
            subjects=[first.seeds[0].id],
            rationale="Still proposed",
            proposed_by=Actor.LEAD_AGENT,
        )

        running_beta = await tx.create_lead(
            "beta",
            specialist="email-recon",
            subjects=[second.seeds[0].id],
            rationale="Check email",
            proposed_by=Actor.ANALYST,
        )
        await tx.transition_lead(running_beta.id, LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(running_beta.id, LeadState.RUNNING, actor=Actor.SYSTEM)

        done_beta = await tx.create_lead(
            "beta",
            specialist="web-researcher",
            subjects=[second.seeds[0].id],
            rationale="Already finished",
            proposed_by=Actor.ANALYST,
        )
        await tx.transition_lead(done_beta.id, LeadState.APPROVED, actor=Actor.ANALYST)
        await tx.transition_lead(done_beta.id, LeadState.RUNNING, actor=Actor.SYSTEM)
        await tx.transition_lead(
            done_beta.id, LeadState.DONE, actor=Actor.SYSTEM, result_summary="Done"
        )

    async with project_lock(project) as lock:
        assert [lead.id for lead in lock.recovered_leads] == [running_acme.id, running_beta.id]

        async with await Store.open(project) as store:
            recovered_acme = await store.get_lead(running_acme.id)
            recovered_beta = await store.get_lead(running_beta.id)
            still_proposed = await store.get_lead(untouched_proposed.id)
            still_done = await store.get_lead(done_beta.id)
            acme_log = await store.audit_log("acme")
            beta_log = await store.audit_log("beta")

    assert recovered_acme.state is LeadState.APPROVED
    assert recovered_acme.started_at is None
    assert recovered_acme.finished_at is None
    assert recovered_beta.state is LeadState.APPROVED
    assert recovered_beta.started_at is None
    assert recovered_beta.finished_at is None
    assert still_proposed.state is LeadState.PROPOSED
    assert still_done.state is LeadState.DONE

    acme_recovery = acme_log[-1]
    assert acme_recovery.actor is Actor.SYSTEM
    assert acme_recovery.action == "lead_approved"
    assert acme_recovery.subject == running_acme.id
    assert acme_recovery.details["from"] == "running"
    assert acme_recovery.details["to"] == "approved"

    beta_recovery = beta_log[-1]
    assert beta_recovery.actor is Actor.SYSTEM
    assert beta_recovery.action == "lead_approved"
    assert beta_recovery.subject == running_beta.id
    assert beta_recovery.details["from"] == "running"
    assert beta_recovery.details["to"] == "approved"


async def test_failed_recovery_releases_the_lock(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    with sqlite3.connect(project / "vante.db") as conn:
        conn.execute("PRAGMA user_version = 9999")
    conn.close()

    with pytest.raises(StoreVersionError):
        async with project_lock(project):
            pass

    # Lock must not remain held after recovery raises.
    (project / "vante.db").unlink()
    async with project_lock(project) as lock:
        assert lock.recovered_leads == ()


def _wal_size(db_path: Path) -> int:
    wal = db_path.with_name(f"{db_path.name}-wal")
    return wal.stat().st_size if wal.exists() else 0


async def test_releasing_lock_truncates_wal_of_both_databases(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    vante_db = project / "vante.db"
    checkpoints_db = project / "checkpoints.db"

    # Prepare a WAL-mode checkpoints.db (the schema LangGraph creates).
    cp_init = sqlite3.connect(checkpoints_db, isolation_level=None)
    cp_init.execute("PRAGMA journal_mode = WAL")
    cp_init.execute("CREATE TABLE checkpoints (id TEXT PRIMARY KEY, payload BLOB)")
    cp_init.close()

    # Keep idle connections open so SQLite does not auto-delete -wal on writer close;
    # only an explicit PRAGMA wal_checkpoint(TRUNCATE) empties the -wal files.
    idle_vante = sqlite3.connect(vante_db, isolation_level=None)
    idle_cp = sqlite3.connect(checkpoints_db, isolation_level=None)
    try:
        idle_vante.execute("SELECT count(*) FROM investigations").fetchall()
        idle_cp.execute("SELECT count(*) FROM checkpoints").fetchall()

        async with project_lock(project):
            await new_investigation(project, "acme", ["domain:example.com"])
            cp_writer = sqlite3.connect(checkpoints_db, isolation_level=None)
            try:
                cp_writer.execute("INSERT INTO checkpoints VALUES (?, ?)", ("cp1", b"x" * 4096))
            finally:
                cp_writer.close()

            assert _wal_size(vante_db) > 0
            assert _wal_size(checkpoints_db) > 0

        assert _wal_size(vante_db) == 0
        assert _wal_size(checkpoints_db) == 0
    finally:
        idle_vante.close()
        idle_cp.close()


async def test_releasing_lock_does_not_create_missing_checkpoints_db(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    assert not (project / "checkpoints.db").exists()

    async with project_lock(project):
        await new_investigation(project, "acme", ["domain:example.com"])

    assert not (project / "checkpoints.db").exists()
    assert _wal_size(project / "vante.db") == 0


async def test_releasing_lock_after_exception_still_truncates_wal(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    vante_db = project / "vante.db"

    async def _fail_inside_lock() -> None:
        async with project_lock(project):
            await new_investigation(project, "acme", ["domain:example.com"])
            assert _wal_size(vante_db) > 0
            raise RuntimeError("mid-session failure")

    idle_vante = sqlite3.connect(vante_db, isolation_level=None)
    try:
        idle_vante.execute("SELECT count(*) FROM investigations").fetchall()
        with pytest.raises(RuntimeError, match="mid-session failure"):
            await _fail_inside_lock()

        assert _wal_size(vante_db) == 0
    finally:
        idle_vante.close()


def test_cli_writing_commands_fail_when_locked_while_readers_still_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    import httpx
    from fake_containers import FakeContainerCli
    from test_adapters_dns import RESOLVER, replay_fixtures
    from typer.testing import CliRunner

    from vante import cli
    from vante.cli import app

    runner = CliRunner()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(replay_fixtures))
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)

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


def test_cli_writing_command_recovers_running_lead_and_truncates_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from fake_containers import FakeContainerCli
    from typer.testing import CliRunner

    from vante import cli
    from vante.cli import app

    runner = CliRunner()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)

    project = asyncio.run(init_project(tmp_path / "case"))
    created = asyncio.run(new_investigation(project, "acme", ["domain:example.com"]))
    monkeypatch.chdir(project)

    async def leave_running_lead() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            lead = await tx.create_lead(
                "acme",
                specialist="infra-mapper",
                subjects=[created.seeds[0].id],
                rationale="Left running on crash",
                proposed_by=Actor.ANALYST,
            )
            await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)
            await tx.transition_lead(lead.id, LeadState.RUNNING, actor=Actor.SYSTEM)

    asyncio.run(leave_running_lead())

    idle_vante = sqlite3.connect(project / "vante.db", isolation_level=None)
    try:
        idle_vante.execute("SELECT count(*) FROM investigations").fetchall()
        result = runner.invoke(app, ["inv", "new", "beta"])
        assert result.exit_code == 0, result.output
        assert _wal_size(project / "vante.db") == 0
    finally:
        idle_vante.close()

    async def check_recovered() -> None:
        async with await Store.open(project) as store:
            [lead] = await store.list_leads("acme")
            assert lead.state is LeadState.APPROVED
            log = await store.audit_log("acme")
            assert log[-1].actor is Actor.SYSTEM
            assert log[-1].action == "lead_approved"
            assert log[-1].subject == lead.id

    asyncio.run(check_recovered())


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


async def test_acquiring_lock_removes_leftover_run_directories_and_records_system_audit(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    runs_dir = project / "artifacts" / ".runs"
    runs_dir.mkdir(parents=True)

    first = runs_dir / "feedface"
    nested = first / "nested"
    nested.mkdir(parents=True)
    raw = nested / "raw.txt"
    raw.write_text("unredacted-secret", encoding="utf-8")
    raw.chmod(0o400)
    nested.chmod(0o000)

    second = runs_dir / "deadbeef"
    second.mkdir()
    (second / "capture.json").write_text("{}", encoding="utf-8")
    second.chmod(0o000)

    async with project_lock(project) as lock:
        assert lock.removed_run_dirs == ("deadbeef", "feedface")
        assert runs_dir.is_dir()
        assert list(runs_dir.iterdir()) == []

    async with await Store.open(project) as store:
        [entry] = await store.audit_log()

    assert entry.investigation is None
    assert entry.actor is Actor.SYSTEM
    assert entry.action == "run_directories_removed"
    assert entry.subject is None
    assert entry.details == {"count": 2, "directories": ["deadbeef", "feedface"]}


async def test_acquiring_lock_with_missing_or_empty_runs_dir_writes_no_audit_entry(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    runs_dir = project / "artifacts" / ".runs"
    assert not runs_dir.exists()

    async with project_lock(project) as lock:
        assert lock.removed_run_dirs == ()
    assert not runs_dir.exists()

    runs_dir.mkdir(parents=True)
    async with project_lock(project) as lock:
        assert lock.removed_run_dirs == ()
    assert runs_dir.is_dir()

    async with await Store.open(project) as store:
        assert await store.audit_log() == []


async def test_run_directory_cleanup_never_follows_symlinks_outside_project(
    tmp_path: Path,
) -> None:
    import stat

    project = await init_project(tmp_path / "case")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("safe", encoding="utf-8")
    outside_file.chmod(0o400)
    outside_dir.chmod(0o500)

    runs_dir = project / "artifacts" / ".runs"
    runs_dir.mkdir(parents=True)
    nested_run = runs_dir / "run1"
    nested_run.mkdir()
    (nested_run / "link-file").symlink_to(outside_file)
    (nested_run / "link-dir").symlink_to(outside_dir)
    (runs_dir / "top-link").symlink_to(outside_dir)

    try:
        async with project_lock(project) as lock:
            assert lock.removed_run_dirs == ("run1", "top-link")
            assert list(runs_dir.iterdir()) == []

        assert outside_dir.is_dir()
        assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o500
        assert outside_file.read_text(encoding="utf-8") == "safe"
        assert stat.S_IMODE(outside_file.stat().st_mode) == 0o400
    finally:
        outside_dir.chmod(0o700)
        outside_file.chmod(0o600)


async def test_run_directory_cleanup_refuses_symlinked_runs_directory(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    outside_dir = tmp_path / "outside_runs"
    outside_dir.mkdir()
    sentinel = outside_dir / "important"
    sentinel.mkdir()
    (sentinel / "data.txt").write_text("keep", encoding="utf-8")

    runs_link = project / "artifacts" / ".runs"
    runs_link.symlink_to(outside_dir)

    async with project_lock(project) as lock:
        assert lock.removed_run_dirs == ()

    assert runs_link.is_symlink()
    assert (sentinel / "data.txt").read_text(encoding="utf-8") == "keep"
    async with await Store.open(project) as store:
        assert await store.audit_log() == []


def test_cli_readonly_commands_keep_leftover_run_dirs_while_writing_command_removes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from fake_containers import FakeContainerCli
    from typer.testing import CliRunner

    from vante import cli
    from vante.cli import app

    runner = CliRunner()
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)
    # The fixture registry's pinned adapters, so `doctor` doesn't depend on which real
    # adapters exist and whether images.lock pins them yet.
    fixtures = Path(__file__).parent / "fixtures" / "registry"
    fixture_registry = load_registry(
        adapters_dir=fixtures / "adapters", lock=fixtures / "images.lock"
    )
    pinned = Registry(
        {name: a for name, a in fixture_registry.adapters.items() if a.runnable},
        fixture_registry.images,
    )
    monkeypatch.setattr(cli, "adapter_registry", lambda: pinned)

    project = asyncio.run(init_project(tmp_path / "case"))
    asyncio.run(new_investigation(project, "acme", ["domain:example.com"]))
    monkeypatch.chdir(project)

    leftover = project / "artifacts" / ".runs" / "crashed01"
    leftover.mkdir(parents=True)
    raw = leftover / "raw.jsonl"
    raw.write_text('{"raw": "unredacted"}\n', encoding="utf-8")

    # Read-only commands must not remove leftover run directories.
    for args in (["ls"], ["export"], ["doctor"]):
        result = runner.invoke(app, args)
        # doctor exits 1 while a shipped adapter has no image pinned yet, which is the case
        # between adding an adapter and the images workflow pinning it; it must still run.
        allowed = (0, 1) if args == ["doctor"] else (0,)
        assert result.exit_code in allowed, f"{args!r} failed: {result.output}"
        assert result.exception is None or isinstance(result.exception, SystemExit), args
        assert raw.is_file(), f"{args!r} removed the leftover run directory"

    # A writing command takes project_lock, removes the leftover, and audits it.
    write_result = runner.invoke(app, ["inv", "new", "beta"])
    assert write_result.exit_code == 0, write_result.output
    assert not leftover.exists()

    async def check_audit() -> None:
        async with await Store.open(project) as store:
            entries = [e for e in await store.audit_log() if e.action == "run_directories_removed"]
            assert len(entries) == 1
            assert entries[0].investigation is None
            assert entries[0].actor is Actor.SYSTEM
            assert entries[0].details == {"count": 1, "directories": ["crashed01"]}

    asyncio.run(check_audit())
