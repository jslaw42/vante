"""What container runs leave behind: run directories, leases and stale leftovers."""

import stat
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from adapter_runs import run_adapter
from container_run_support import (
    STALE_CLEANUP,
    TOR,
    failed,
    no_run_directories,
    only_run,
    write_config,
)
from fake_containers import FakeContainerCli, jsonl
from fake_registry import E1, FOUND_WWW
from fake_registry import SUBFINDER_IMAGE as IMAGE
from fake_registry import fixture_registry as registry

from vante.adapters.base import (
    RunnerError,
)
from vante.container_runner import Completed, _cleanup, _hardening, _network, _process, remove_stale
from vante.ingest import IngestError
from vante.schema import (
    ArtifactRecord,
)

pytestmark = pytest.mark.usefixtures("clean_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


async def test_run_directory_is_removed_when_ingest_refuses_the_records(project: Path) -> None:
    bad_capture = ArtifactRecord(
        path="subfinder.jsonl",
        sha256="0" * 64,
        media_type="application/x-ndjson",
    )
    containers = FakeContainerCli(
        stdout=FOUND_WWW + jsonl(bad_capture),
        writes={"subfinder.jsonl": b"actual bytes\n"},
    )

    await failed(project, containers, IngestError)

    run, _ = only_run(containers)
    assert not run.run_dir.exists()


async def test_cleanup_doesnt_follow_symlinks_the_container_left_out_of_the_run_directory(
    project: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "id_ed25519"
    outside.write_text("secret", encoding="utf-8")
    outside.chmod(0o400)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir(mode=0o500)
    outside_dir.chmod(0o500)
    runs_dir = project / "artifacts" / ".runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.chmod(0o750)

    def lock_up(run_dir: Path) -> None:
        # A run that leaves symlinks to a host file and directory inside a locked directory.
        locked = run_dir / "locked"
        locked.mkdir()
        (locked / "key").symlink_to(outside)
        (locked / "dir").symlink_to(outside_dir)
        locked.chmod(0o000)

    containers = FakeContainerCli(stdout=FOUND_WWW, prepare=lock_up)

    try:
        await run_adapter(
            project, "subfinder", E1, "acme", registry=registry(), containers=containers
        )

        assert no_run_directories(project)
        assert stat.S_IMODE(outside.stat().st_mode) == 0o400
        assert outside.read_text(encoding="utf-8") == "secret"
        assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o500
        assert stat.S_IMODE(runs_dir.stat().st_mode) == 0o750
    finally:
        outside_dir.chmod(0o700)


async def test_cleanup_removes_a_0o000_subdirectory_containing_a_file(project: Path) -> None:
    def lock_subdir(run_dir: Path) -> None:
        nested = run_dir / "secret"
        nested.mkdir()
        payload = nested / "capture.txt"
        payload.write_text("data", encoding="utf-8")
        payload.chmod(0o400)
        nested.chmod(0o000)

    containers = FakeContainerCli(stdout=FOUND_WWW, prepare=lock_subdir)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    assert no_run_directories(project)


async def test_cleanup_removes_a_0o000_run_directory_without_mutating_parent_permissions(
    project: Path,
) -> None:
    runs_dir = project / "artifacts" / ".runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.chmod(0o750)

    def lock_run_dir(run_dir: Path) -> None:
        (run_dir / "capture.txt").write_text("data", encoding="utf-8")
        run_dir.chmod(0o000)

    containers = FakeContainerCli(stdout=FOUND_WWW, prepare=lock_run_dir)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    assert no_run_directories(project)
    assert stat.S_IMODE(runs_dir.stat().st_mode) == 0o750


async def test_every_container_and_network_of_a_run_is_leased_until_after_its_timeout(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW)
    started = time.time()

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    _, token = only_run(containers)
    leases = {
        command[command.index(f"vante.run={token}") + 2]
        for command in containers.log
        if f"vante.run={token}" in command
    }
    assert len(leases) == 1
    [lease] = leases
    # The fixture's 300 s timeout, plus 300 s for setup, the kill deadline and teardown.
    expires = int(lease.removeprefix("vante.expires="))
    assert started + 600 - 1 <= expires <= time.time() + 600
    labelled = [c[:2] for c in containers.log if f"vante.run={token}" in c]
    assert labelled == [("network", "create"), ("run", "-d"), ("run", "--rm")]


async def test_a_run_first_removes_labelled_leftovers_whose_lease_is_past(
    project: Path, host: Callable[[str], None]
) -> None:
    now = int(time.time())
    containers = FakeContainerCli(
        stdout=FOUND_WWW,
        leftovers=(
            f"vante-forwarder-aaaa\t{now - 10}\n"
            f"vante-busy\t{now + 600}\n"
            # Labelled by a vante from before leases, which may still be running it.
            "vante-unleased\t\n"
            "vante-garbled\tsoon\n"
            f"vante-aaaa\t{now - 10}\n"
        ),
        leftover_networks=f"vante-egress-aaaa\t{now - 10}\nvante-egress-busy\t{now + 600}\n",
    )

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, _ = only_run(containers)
    assert containers.log == [
        ("image", "inspect", "--format", "{{.Id}}", IMAGE),
        *STALE_CLEANUP,
        ("rm", "-f", "vante-forwarder-aaaa", "vante-aaaa"),
        ("network", "rm", "vante-egress-aaaa"),
        run.args,
    ]


async def test_a_container_cli_that_cant_list_leftovers_doesnt_stop_the_run(
    project: Path, host: Callable[[str], None]
) -> None:
    broken = Completed(exit_status=1, stdout="vante-x\t1\n", stderr="unknown flag: --format\n")
    containers = FakeContainerCli(stdout=FOUND_WWW, results={"ps": broken, "network ls": broken})

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    assert not [c for c in containers.calls if c.args[0] == "rm" or c.args[:2] == ("network", "rm")]


def test_a_runs_lease_outlasts_its_setup_kill_and_cleanup_deadlines() -> None:
    bounded = _network._SETUP_DEADLINE + _process.KILL_DEADLINE + _cleanup._CLEANUP_DEADLINE
    assert bounded < _hardening.LEASE_MARGIN


async def test_leftovers_are_only_removed_once_both_containers_and_networks_are_listed() -> None:
    # Removing containers and then failing to list networks would hide what was removed.
    broken = Completed(exit_status=1, stdout="", stderr="permission denied\n")
    containers = FakeContainerCli(leftovers="vante-old\t1\n", results={"network ls": broken})

    with pytest.raises(RunnerError, match="couldn't list the leftover networks"):
        await remove_stale(containers)

    assert not [c for c in containers.calls if c.args[0] == "rm"]
