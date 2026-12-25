"""What `vante doctor` says about the project's mount and the leftovers of earlier runs.

The container CLI is a fake that never runs Docker, and proxies are fake networks, so
nothing touches the network.
"""

import asyncio
import os
from pathlib import Path

import pytest
from doctor_support import check
from fake_containers import FakeContainerCli
from fake_registry import FORWARDER_IMAGE as FORWARDER
from fake_registry import SUBFINDER_IMAGE as SUBFINDER

from vante.adapters.registry import Registry
from vante.config import Config
from vante.doctor import EffectiveConfig, Machine, Status, diagnose

pytestmark = pytest.mark.usefixtures("registry_specialists", "provider_key")


MAIGRET = "ghcr.io/jslaw42/vante-adapter-maigret@sha256:" + "ef" * 32


def mount_check(containers: FakeContainerCli) -> tuple[str, ...]:
    [run] = [c.args for c in containers.calls if c.args[0] == "run" and "--mount" in c.args]
    return run


@pytest.mark.usefixtures("nonroot_uid")
async def test_the_project_is_mounted_into_a_hardened_container_without_network(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli()

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    mounted = check(report.project, str(bare_project))
    assert mounted.status is Status.OK
    assert mounted.detail == "the container runtime can mount it"
    args = mount_check(containers)
    uid, gid = os.getuid(), os.getgid()
    for flags in (
        ("--rm", "--pull", "never"),
        ("--read-only",),
        ("--cap-drop", "ALL"),
        ("--security-opt", "no-new-privileges"),
        ("--user", f"{uid}:{gid}"),
        ("--network", "none"),
        ("--entrypoint", "python3", FORWARDER),
    ):
        assert any(args[i : i + len(flags)] == flags for i in range(len(args))), flags
    assert str(bare_project.resolve() / "artifacts" / ".runs") in args[args.index("--mount") + 1]
    assert list((bare_project / "artifacts" / ".runs").iterdir()) == []


@pytest.mark.usefixtures("nonroot_uid")
async def test_a_project_the_runtime_cant_mount_stops_container_adapters_with_a_hint(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(unmountable=True)

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    mounted = check(report.project, str(bare_project))
    assert mounted.status is Status.FAILED
    assert "move the project there, or share its path with the VM" in mounted.detail
    assert check(report.adapters, "subfinder").detail == (
        "can't run: the project mount check failed (see Project)"
    )
    assert check(report.adapters, "dns").status is Status.OK


@pytest.mark.usefixtures("nonroot_uid")
async def test_a_project_vante_cant_write_run_directories_in_fails_the_mount_check_only(
    pinned: Registry, bare_project: Path
) -> None:
    (bare_project / "artifacts").write_text("not a directory")

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    mounted = check(report.project, str(bare_project))
    assert mounted.status is Status.FAILED
    assert mounted.detail.startswith("vante couldn't create a run directory in the project: ")
    # The rest of the report is still there.
    assert check(report.adapters, "dns").status is Status.OK
    assert check(report.adapters, "subfinder").status is Status.FAILED


async def test_outside_a_project_the_mount_check_is_skipped(pinned: Registry) -> None:
    containers = FakeContainerCli()

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=None),
    )

    assert [(c.name, c.status, c.detail) for c in report.project] == [
        ("mount", Status.SKIPPED, "not checked: not in a project")
    ]
    assert check(report.adapters, "subfinder").status is Status.OK


async def test_without_a_pinned_image_present_the_mount_check_is_skipped(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER, MAIGRET, SUBFINDER})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert check(report.project, str(bare_project)).detail == (
        "not checked: no pinned image is present to check it with"
    )
    assert not any(c.args[0] == "run" for c in containers.calls)


@pytest.mark.usefixtures("nonroot_uid")
async def test_leftovers_whose_lease_is_past_are_removed_and_others_left_alone(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(
        leftovers="vante-old\t1000\nvante-unleased\t\nvante-live\t9999999999\n",
        leftover_networks="vante-egress-old\t1000\nvante-egress-unleased\tsoon\n",
    )

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert [(c.name, c.status, c.detail) for c in report.leftovers] == [
        ("container vante-old", Status.OK, "removed: its lease ran out"),
        (
            "container vante-unleased",
            Status.WARNING,
            "left alone: it has no lease vante can read, so another vante may still be using "
            "it; remove it yourself if none is running",
        ),
        (
            "container vante-live",
            Status.OK,
            "left alone: its lease hasn't run out, so a run may still use it",
        ),
        ("network vante-egress-old", Status.OK, "removed: its lease ran out"),
        (
            "network vante-egress-unleased",
            Status.WARNING,
            "left alone: it has no lease vante can read, so another vante may still be using "
            "it; remove it yourself if none is running",
        ),
    ]
    assert ("rm", "-f", "vante-old") in containers.log
    assert ("network", "rm", "vante-egress-old") in containers.log
    assert containers.log.index(("rm", "-f", "vante-old")) < containers.log.index(
        mount_check(containers)
    )
    assert report.ok


async def test_without_leftovers_there_is_nothing_to_clean_up(
    pinned: Registry, bare_project: Path
) -> None:
    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert [(c.name, c.status, c.detail) for c in report.leftovers] == [
        ("leftovers", Status.OK, "none")
    ]


@pytest.mark.usefixtures("nonroot_uid")
async def test_leftover_run_directories_are_reported_without_removing_them(
    pinned: Registry, bare_project: Path
) -> None:
    runs_dir = bare_project / "artifacts" / ".runs"
    first = runs_dir / "feedface"
    first.mkdir(parents=True)
    raw = first / "raw.txt"
    raw.write_text("unredacted", encoding="utf-8")
    second = runs_dir / "deadbeef"
    second.mkdir()

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    expected_detail = (
        "left alone under artifacts/.runs: a live run may still use it, or a killed run left "
        "it behind; the next writing command removes it"
    )
    assert [(c.name, c.status, c.detail) for c in report.leftovers] == [
        ("run directory deadbeef", Status.WARNING, expected_detail),
        ("run directory feedface", Status.WARNING, expected_detail),
    ]
    assert report.ok
    # Doctor is read-only for run directories, even after running the mount check.
    assert raw.read_text(encoding="utf-8") == "unredacted"
    assert second.is_dir()


async def test_leftover_run_directories_are_reported_even_without_a_container_runtime(
    pinned: Registry, bare_project: Path
) -> None:
    leftover = bare_project / "artifacts" / ".runs" / "deadbeef"
    leftover.mkdir(parents=True)

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(not_installed=True), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert [(c.name, c.status) for c in report.leftovers] == [
        ("run directory deadbeef", Status.WARNING)
    ]
    assert leftover.is_dir()


async def test_unreadable_runs_directory_is_reported_as_a_warning_without_crashing(
    pinned: Registry, bare_project: Path
) -> None:
    if os.getuid() == 0:  # pragma: no cover - root bypasses 0o000 permissions
        pytest.skip("root can read 0o000 directories")
    runs_dir = bare_project / "artifacts" / ".runs"
    runs_dir.mkdir(parents=True)
    runs_dir.chmod(0o000)
    try:
        report = await diagnose(
            pinned,
            Machine(containers=FakeContainerCli(not_installed=True), env={}),
            EffectiveConfig(config=Config(), project=bare_project),
        )
    finally:
        runs_dir.chmod(0o700)

    [warning] = report.leftovers
    assert warning.name == "run directories"
    assert warning.status is Status.WARNING
    assert warning.detail.startswith("not checked: ")


@pytest.mark.usefixtures("nonroot_uid")
async def test_cancelling_doctor_during_mount_check_removes_the_container_and_run_dir(
    pinned: Registry, bare_project: Path
) -> None:
    mount_started = asyncio.Event()
    rm_started = asyncio.Event()
    release_rm = asyncio.Event()
    completed: list[tuple[str, ...]] = []

    async def gate(args: tuple[str, ...]) -> None:
        if args[0] == "run" and "--mount" in args:
            mount_started.set()
            await asyncio.Event().wait()
        if args[0] == "rm":
            rm_started.set()
            await release_rm.wait()
        completed.append(args)

    containers = FakeContainerCli(on_call=gate)
    task = asyncio.create_task(
        diagnose(
            pinned,
            Machine(containers=containers, env={}),
            EffectiveConfig(config=Config(), project=bare_project),
        )
    )
    await asyncio.wait_for(mount_started.wait(), timeout=5)

    # First cancel interrupts the mount check container and starts teardown.
    task.cancel()
    await asyncio.wait_for(rm_started.wait(), timeout=5)

    # Second cancel during teardown must still wait for `rm -f` to complete.
    task.cancel()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    assert not task.done()

    release_rm.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    args = mount_check(containers)
    name = args[args.index("--name") + 1]
    assert containers.log[-1] == ("rm", "-f", name)
    assert completed[-1] == ("rm", "-f", name)
    assert list((bare_project / "artifacts" / ".runs").iterdir()) == []
