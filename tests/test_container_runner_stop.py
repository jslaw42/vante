"""Container runs that time out, are cancelled or interrupted: what is killed and removed."""

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, override

import httpx2
import pytest
from adapter_runs import run_adapter
from container_run_support import (
    TOR,
    failed,
    image_checks,
    no_run_directories,
    only_run,
    proxied_setup,
    snapshot,
    teardown,
    write_config,
)
from fake_containers import FakeContainerCli, jsonl
from fake_registry import E1, FOUND_WWW, HEADER, WWW
from fake_registry import fixture_registry as registry

from vante.adapters.base import (
    RunnerError,
)
from vante.adapters.run import AdapterRunRequest
from vante.container_runner import _cleanup, _network, _run
from vante.runner import AdapterRunner, AdapterRunResult
from vante.store import Store

pytestmark = pytest.mark.usefixtures("clean_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


async def test_a_run_that_outlasts_its_timeout_is_killed_and_stores_nothing(
    project: Path,
) -> None:
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    _, token = only_run(containers)
    assert containers.kills == [f"vante-{token}"]


async def test_a_run_that_times_out_while_awaiting_stderr_after_stdout_eof_is_killed_cleanly(
    project: Path,
) -> None:
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=b"still running\n", stderr_hangs=True)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert containers.kills == [f"vante-{token}"]
    assert not run.run_dir.exists()


async def test_kill_retries_when_the_first_kill_races_container_startup(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_run, "_KILL_RETRY_INTERVAL", 0.01)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True, ignore_kills=1)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert containers.kills == [f"vante-{token}", f"vante-{token}"]
    process = containers.processes[f"vante-{token}"]
    assert process.closed
    assert not process.killed_locally
    assert not run.run_dir.exists()


async def test_kill_stops_retrying_at_its_deadline_instead_of_hanging_forever(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_run, "_KILL_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(_run, "KILL_DEADLINE", 0.04)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True, ignore_kills=100)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert len(containers.kills) >= 2
    assert all(name == f"vante-{token}" for name in containers.kills)
    process = containers.processes[f"vante-{token}"]
    assert process.killed_locally
    assert process.closed
    assert not run.run_dir.exists()


async def test_kill_bounds_a_stalled_kill_cli_by_its_deadline_and_removes_run_dir(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_run, "_KILL_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(_run, "KILL_DEADLINE", 0.04)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True, kill_hangs=True)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert containers.kills == [f"vante-{token}"]
    process = containers.processes[f"vante-{token}"]
    assert process.killed_locally
    assert process.closed
    assert not run.run_dir.exists()


async def test_a_cancelled_run_kills_its_container_and_stores_nothing(project: Path) -> None:
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True)
    before = await snapshot(project)
    task = asyncio.create_task(
        run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)
    )
    while not containers.runs and not task.done():
        await asyncio.sleep(0)
    if task.done():
        await task

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _, token = only_run(containers)
    assert containers.kills == [f"vante-{token}"]
    assert await snapshot(project) == before
    assert no_run_directories(project)


async def test_a_failed_proxied_run_removes_the_forwarder_and_network(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=b"[FTL] boom\n", exit_status=2)

    await failed(project, containers)

    run, token = only_run(containers)
    assert containers.log == [*image_checks(), *proxied_setup(token), run.args, *teardown(token)]


async def test_a_proxied_run_that_times_out_is_killed_then_its_forwarder_and_network_removed(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert containers.log == [
        *image_checks(),
        *proxied_setup(token),
        run.args,
        ("kill", f"vante-{token}"),
        *teardown(token),
    ]


async def test_container_runs_are_capped_by_concurrency_containers_without_blocking_native(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fake_dns import RESOLVER, replay_fixtures

    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    (project / "vante.toml").write_text("[concurrency]\ncontainers = 2\n", encoding="utf-8")

    active = 0
    peak = 0
    two_running = asyncio.Event()
    release = asyncio.Event()

    class TrackingCli(FakeContainerCli):
        @override
        async def run(self, args, *, stdin: bytes, env=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_running.set()
            try:
                await release.wait()
                return await super().run(args, stdin=stdin, env=env)
            finally:
                active -= 1

    containers = TrackingCli(stdout=FOUND_WWW)

    async with await Store.open(project) as store:
        runner = AdapterRunner(
            project=project,
            store=store,
            registry=registry(),
            containers=containers,
            transport=httpx2.MockTransport(replay_fixtures),
        )

        def run(adapter: str) -> Coroutine[Any, Any, AdapterRunResult]:
            return runner.run(
                AdapterRunRequest(adapter=adapter, entities=(E1,), investigation="acme")
            )

        tasks = [asyncio.create_task(run("subfinder")) for _ in range(5)]
        await asyncio.wait_for(two_running.wait(), timeout=2.0)
        # Give other tasks a chance to slip past if there were no cap.
        await asyncio.sleep(0.02)
        assert active == 2
        assert peak == 2

        # Native runs do not consume container slots even while the container cap is saturated.
        dns_result = await asyncio.wait_for(run("dns"), timeout=2.0)
        assert dns_result.summary.new_entities

        release.set()
        results = await asyncio.gather(*tasks)
        assert len(results) == 5
        assert peak == 2
        assert len(containers.runs) == 5


async def test_a_cancelled_proxied_run_kills_its_container_and_removes_forwarder_and_network(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True)
    before = await snapshot(project)
    task = asyncio.create_task(
        run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)
    )
    while not containers.runs and not task.done():
        await asyncio.sleep(0)
    if task.done():
        await task

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    run, token = only_run(containers)
    assert containers.log == [
        *image_checks(),
        *proxied_setup(token),
        run.args,
        ("kill", f"vante-{token}"),
        *teardown(token),
    ]
    assert await snapshot(project) == before
    assert no_run_directories(project)


async def test_a_run_cancelled_while_the_forwarder_starts_still_removes_the_network(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, hanging={"exec"})
    task = asyncio.create_task(
        run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)
    )
    while not any(c.args[0] == "exec" for c in containers.calls) and not task.done():
        await asyncio.sleep(0)
    if task.done():
        await task

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log == [*image_checks(), *proxied_setup(token), *teardown(token)]
    assert containers.runs == []
    assert no_run_directories(project)


@pytest.mark.usefixtures("nonroot_uid")
async def test_a_proxied_run_cancelled_during_teardown_finishes_rm_and_network_rm_before_reraising(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    rm_started = asyncio.Event()
    release_rm = asyncio.Event()
    completed: list[tuple[str, ...]] = []

    async def gate(args: tuple[str, ...]) -> None:
        if args[0] == "rm":
            rm_started.set()
            await release_rm.wait()
        completed.append(args)

    containers = FakeContainerCli(stdout=FOUND_WWW, on_call=gate)
    before = await snapshot(project)
    task = asyncio.create_task(
        run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)
    )
    await asyncio.wait_for(rm_started.wait(), timeout=5)

    task.cancel()
    # Teardown must not be abandoned while `rm -f` is still running; `asyncio.shield` alone
    # lets the caller unwind immediately so `asyncio.run` cancels the teardown task.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    assert not task.done()

    release_rm.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    run, token = only_run(containers)
    assert containers.log == [*image_checks(), *proxied_setup(token), run.args, *teardown(token)]
    assert completed[-2:] == teardown(token)
    assert await snapshot(project) == before
    assert no_run_directories(project)


@pytest.mark.usefixtures("nonroot_uid")
async def test_a_proxied_run_cancelled_during_stalled_teardown_bounds_cleanup_by_its_deadline(
    project: Path, tmp_path: Path, host: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cleanup, "_CLEANUP_DEADLINE", 0.05)
    write_config(tmp_path, TOR)
    rm_started = asyncio.Event()
    release_rm = asyncio.Event()

    async def stall_rm(args: tuple[str, ...]) -> None:
        if args[0] == "rm":
            rm_started.set()
            await release_rm.wait()

    containers = FakeContainerCli(stdout=FOUND_WWW, on_call=stall_rm)
    task = asyncio.create_task(
        run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)
    )
    try:
        await asyncio.wait_for(rm_started.wait(), timeout=5)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done, "teardown exceeded its cleanup deadline"
        with pytest.raises(asyncio.CancelledError):
            task.result()
    finally:
        release_rm.set()
        if not task.done():
            await asyncio.wait({task}, timeout=1)

    assert no_run_directories(project)


@pytest.mark.usefixtures("nonroot_uid")
async def test_a_keyboard_interrupt_during_proxied_setup_still_tears_down_before_reraising(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)

    async def interrupt_probe(args: tuple[str, ...]) -> None:
        if args[0] == "exec":
            raise KeyboardInterrupt

    containers = FakeContainerCli(stdout=FOUND_WWW, on_call=interrupt_probe)

    with pytest.raises(KeyboardInterrupt):
        await run_adapter(
            project, "subfinder", E1, "acme", registry=registry(), containers=containers
        )

    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log == [*image_checks(), *proxied_setup(token), *teardown(token)]
    assert containers.runs == []
    assert no_run_directories(project)


@pytest.mark.usefixtures("nonroot_uid")
async def test_a_run_cancelled_while_killing_its_container_finishes_kill_before_reraising(
    project: Path,
) -> None:
    kill_started = asyncio.Event()
    release_kill = asyncio.Event()
    kill_completed = False

    class GatedKillCli(FakeContainerCli):
        @override
        async def kill(self, name: str) -> None:
            nonlocal kill_completed
            kill_started.set()
            await release_kill.wait()
            await super().kill(name)
            kill_completed = True

    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = GatedKillCli(stdout=jsonl(HEADER, WWW), hangs=True)
    task = asyncio.create_task(
        run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)
    )
    await asyncio.wait_for(kill_started.wait(), timeout=5)

    task.cancel()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    assert not task.done()

    release_kill.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    _, token = only_run(containers)
    assert kill_completed
    assert containers.kills == [f"vante-{token}"]
    assert no_run_directories(project)


@pytest.mark.parametrize("stuck", ["network create", "run", "network connect", "inspect", "exec"])
async def test_a_proxied_setup_that_stalls_is_refused_within_its_deadline_and_torn_down(
    project: Path,
    tmp_path: Path,
    host: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    stuck: str,
) -> None:
    # Unbounded, a stalled daemon would outlast the run's lease, and another vante would then
    # remove the live run's forwarder and network as stale.
    monkeypatch.setattr(_network, "_SETUP_DEADLINE", 0.05)
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, hanging={stuck})

    message = await failed(project, containers, RunnerError)

    assert message == "setting up the egress network took longer than 0.05 s; the run is refused"
    assert containers.runs == []
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log[-2:] == teardown(token)
