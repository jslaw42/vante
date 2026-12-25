"""How `DockerCli` ends the processes it starts: on a timeout, a cancellation and Ctrl-C."""

import asyncio
import contextlib
import gc
import json
import os
import signal
import sys
import time
from collections.abc import Coroutine, Mapping
from pathlib import Path
from typing import Any

import pytest
from container_cli_support import KNOWN_IMAGE, REAL_START

from vante.container_runner import ContainerProcess, DockerCli
from vante.container_runner._process import Subprocess


async def test_cancelling_kill_terminates_and_reaps_the_subprocess(
    stand_in_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = stand_in_cli.with_name("kill.pid")
    stalled = stand_in_cli.with_name("stalled-docker")
    stalled.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        "from pathlib import Path\n"
        f"ready = Path({str(ready)!r})\n"
        "tmp = ready.with_suffix('.tmp')\n"
        "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
        "os.replace(tmp, ready)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    stalled.chmod(0o755)

    started: list[asyncio.subprocess.Process] = []

    async def record_start(
        self: DockerCli, *args: str, env: Mapping[str, str] | None = None, **streams: int
    ) -> asyncio.subprocess.Process:
        process = await REAL_START(self, *args, env=env, **streams)
        started.append(process)
        return process

    monkeypatch.setattr(DockerCli, "_start", record_start)

    task = asyncio.create_task(DockerCli(str(stalled)).kill("vante-0123456789abcdef"))
    try:
        async with asyncio.timeout(5):
            while not ready.exists() and not task.done():
                await asyncio.sleep(0.01)
            if task.done():
                await task
        pid = int(ready.read_text(encoding="utf-8"))

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        [process] = started
        assert process.returncode == -signal.SIGKILL
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        for process in started:
            with contextlib.suppress(ProcessLookupError):
                process.kill()


async def test_timeout_during_wait_does_not_poison_reaping_subprocess(
    stand_in_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    original_write = Subprocess._write

    async def slow_write(writer: asyncio.StreamWriter, data: bytes) -> None:
        await gate.wait()
        await original_write(writer, data)

    monkeypatch.setattr(Subprocess, "_write", staticmethod(slow_write))

    # A script that exits immediately without waiting on stdin so `_process.wait()` returns
    # while `_stdin` is still blocked on `gate`.
    quick = stand_in_cli.with_name("quick-docker")
    quick.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(7)\n", encoding="utf-8")
    quick.chmod(0o755)

    process = await DockerCli(str(quick)).run(["run", "image"], stdin=b"payload")
    assert isinstance(process, Subprocess)
    # Wait for the child to exit so `process.wait()` reaches `await self._stdin`.
    assert await process._process.wait() == 7

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.02):
            await process.wait()

    gate.set()
    assert await process.wait() == 7
    assert process._process.stdin is not None
    assert process._process.stdin.is_closing()


async def test_subprocesses_start_in_their_own_session_isolated_from_vantes_process_group(
    stand_in_cli: Path,
) -> None:
    log = stand_in_cli.with_name("sessions.jsonl")
    recorder = stand_in_cli.with_name("session-docker")
    recorder.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"with Path({str(log)!r}).open('a', encoding='utf-8') as out:\n"
        "    out.write(json.dumps({\n"
        "        'cmd': sys.argv[1],\n"
        "        'pid': os.getpid(),\n"
        "        'pgid': os.getpgid(0),\n"
        "        'sid': os.getsid(0),\n"
        "    }) + '\\n')\n"
        "if sys.argv[1] == 'run':\n"
        "    sys.stdin.read()\n",
        encoding="utf-8",
    )
    recorder.chmod(0o755)

    docker = DockerCli(str(recorder))
    await docker.call(["info"])
    process = await docker.run(["run", "image"], stdin=b"")
    await process.wait()
    await docker.kill("vante-0123456789abcdef")
    await docker.has_image(KNOWN_IMAGE)
    await docker.pull(KNOWN_IMAGE)

    vante_pgid = os.getpgid(0)
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r["cmd"] for r in records] == ["info", "run", "kill", "image", "pull"]
    for record in records:
        assert record["pgid"] == record["pid"]
        assert record["sid"] == record["pid"]
        assert record["pgid"] != vante_pgid


@pytest.mark.parametrize(("sigints", "runs"), [(1, 1), (2, 1), (1, 2)])
async def test_sigint_to_vantes_process_group_during_teardown_still_completes_rm_and_network_rm(
    tmp_path: Path, sigints: int, runs: int
) -> None:
    """One SIGINT (direct terminal Ctrl-C) or two (`uv run` forwarding Ctrl-C, or pressing
    Ctrl-C twice) during teardown must still let `rm -f` and `network rm` finish."""
    rm_started = tmp_path / "rm.started"
    first = tmp_path / "first"
    done_log = tmp_path / "completed.jsonl"
    standin = tmp_path / "teardown-docker"
    standin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"started = Path({str(rm_started)!r})\n"
        f"done = Path({str(done_log)!r})\n"
        "if args[:2] == ['network', 'inspect']:\n"
        '    print(\'[{"Subnet":"172.30.0.0/16"}]\')\n'
        "elif args[0] == 'inspect':\n"
        "    print('172.30.0.2')\n"
        "elif args[0] == 'rm':\n"
        f"    first = Path({str(first)!r})\n"
        f"    if {runs} == 2:\n"
        "        try:\n"
        "            first.touch(exist_ok=False)\n"
        "        except FileExistsError:\n"
        "            pass\n"
        "        else:\n"
        "            deadline = time.monotonic() + 4\n"
        "            while not started.exists() and time.monotonic() < deadline:\n"
        "                time.sleep(0.01)\n"
        "            time.sleep(0.4)\n"
        "    tmp = started.with_suffix('.tmp')\n"
        "    tmp.write_text('ready', encoding='utf-8')\n"
        "    os.replace(tmp, started)\n"
        "    time.sleep(0.25)\n"
        "    with done.open('a', encoding='utf-8') as out:\n"
        "        out.write(json.dumps(args) + '\\n')\n"
        "elif args[:2] == ['network', 'rm']:\n"
        "    with done.open('a', encoding='utf-8') as out:\n"
        "        out.write(json.dumps(args) + '\\n')\n",
        encoding="utf-8",
    )
    standin.chmod(0o755)

    driver = (
        "import asyncio, os, sys\n"
        "import httpx2\n"
        "from vante.adapters.images import PinnedImage\n"
        "from vante.config import Config\n"
        "from vante.container_runner import DockerCli, check_egress_path\n"
        "from vante.egress import Egress\n"
        "os.getuid = lambda: 1000\n"
        "forwarder = PinnedImage(\n"
        "    repository='ghcr.io/jslaw42/vante-adapter-egress-forwarder',\n"
        "    tag='1.0.0-aaaaaaaaaaaa',\n"
        f"    digest='sha256:{'11' * 32}',\n"
        ")\n"
        "egress = Egress(profile='tor', proxy=httpx2.URL('socks5h://127.0.0.1:9050'))\n"
        "async def main():\n"
        "    stand_in_cli = DockerCli(sys.argv[1])\n"
        "    checks = [check_egress_path(stand_in_cli, Config(), egress, forwarder) "
        f"for _ in range({runs})]\n"
        "    await asyncio.gather(*checks)\n"
        "try:\n"
        "    asyncio.run(main())\n"
        "except KeyboardInterrupt:\n"
        "    sys.exit(130)\n"
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        driver,
        str(standin),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(5):
            while not rm_started.exists() and child.returncode is None:
                await asyncio.sleep(0.01)
        assert rm_started.exists(), (await child.communicate())[1].decode(errors="replace")

        # Send SIGINT to vante's entire process group, as Ctrl-C in a terminal does.
        for i in range(sigints):
            if i:
                await asyncio.sleep(0.02)
            os.killpg(child.pid, signal.SIGINT)
        _, stderr = await asyncio.wait_for(child.communicate(), timeout=5)
    finally:
        if child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                child.kill()
            await child.wait()

    assert child.returncode == 130, stderr.decode(errors="replace")
    completed = [json.loads(line) for line in done_log.read_text(encoding="utf-8").splitlines()]
    assert len(completed) == 2 * runs
    assert sum(args[:2] == ["rm", "-f"] for args in completed) == runs
    assert sum(args[:2] == ["network", "rm"] for args in completed) == runs
    assert completed[0][:2] == ["rm", "-f"]
    assert completed[-1][:2] == ["network", "rm"]


def _write_forking_stub(
    path: Path,
    ready: Path,
    *,
    detach: bool = False,
    probe: Path | None = None,
    result: Path | None = None,
) -> None:
    if detach:
        if probe is None or result is None:
            raise ValueError("detach=True requires both probe and result paths")
        # Write `ready` from the child AFTER `os.setsid()`, so the test cannot signal
        # the parent's process group before the child has detached into its own session.
        child_body = (
            "    os.setsid()\n"
            "    tmp = ready.with_suffix('.tmp')\n"
            "    tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
            "    os.replace(tmp, ready)\n"
            f"    probe = Path({str(probe)!r})\n"
            f"    result = Path({str(result)!r})\n"
            "    deadline = time.monotonic() + 10\n"
            "    while not probe.exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.01)\n"
            "    try:\n"
            "        os.write(1, b'x')\n"
            "        state = 'open'\n"
            "    except BrokenPipeError:\n"
            "        state = 'closed'\n"
            "    tmp = result.with_suffix('.tmp')\n"
            "    tmp.write_text(state, encoding='utf-8')\n"
            "    os.replace(tmp, result)\n"
            "    os._exit(0)\n"
        )
        parent_body = "time.sleep(60)\n"
    else:
        child_body = (
            "    # Hold inherited stdout open past the caller's deadline.\n"
            "    time.sleep(60)\n"
            "    os._exit(0)\n"
        )
        parent_body = (
            "tmp = ready.with_suffix('.tmp')\n"
            "tmp.write_text(str(child), encoding='utf-8')\n"
            "os.replace(tmp, ready)\n"
            "time.sleep(60)\n"
        )
    path.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        f"ready = Path({str(ready)!r})\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        f"{child_body}"
        f"{parent_body}",
        encoding="utf-8",
    )
    path.chmod(0o755)


async def _wait_for_file(path: Path, *, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not path.exists():
            await asyncio.sleep(0.01)


async def _wait_until_gone(pid: int, *, timeout: float = 2.0) -> None:
    # Wait briefly for init/launchd to reap the SIGKILLed grandchild.
    async with asyncio.timeout(timeout):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.01)


def _kill_recorded_child(ready: Path) -> None:
    if ready.exists():
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(ready.read_text(encoding="utf-8")), signal.SIGKILL)


async def _timeout_after_ready(coro: Coroutine[Any, Any, object], ready: Path) -> float:
    loop = asyncio.get_running_loop()
    armed_at: float | None = None

    async def arm_deadline(deadline: asyncio.Timeout) -> None:
        nonlocal armed_at
        while not ready.exists():
            await asyncio.sleep(0.01)
        armed_at = time.monotonic()
        deadline.reschedule(loop.time() + 0.05)

    async def run_with_deadline() -> None:
        async with asyncio.timeout(5) as deadline:
            trigger = asyncio.create_task(arm_deadline(deadline))
            try:
                await coro
            finally:
                trigger.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await trigger

    with pytest.raises(TimeoutError):
        await run_with_deadline()

    assert armed_at is not None
    return time.monotonic() - armed_at


@pytest.mark.filterwarnings("error")
async def test_timing_out_call_kills_process_group_and_closes_pipes(stand_in_cli: Path) -> None:
    ready = stand_in_cli.with_name("child.pid")
    stub = stand_in_cli.with_name("forking-docker")
    _write_forking_stub(stub, ready)

    try:
        elapsed = await _timeout_after_ready(DockerCli(str(stub)).call(["hang"]), ready)
        assert elapsed < 2.0

        child_pid = int(ready.read_text(encoding="utf-8"))
        await _wait_until_gone(child_pid)
        gc.collect()
    finally:
        _kill_recorded_child(ready)


@pytest.mark.filterwarnings("error")
async def test_timing_out_call_closes_pipes_even_if_detached_child_holds_stdout_open(
    stand_in_cli: Path,
) -> None:
    ready = stand_in_cli.with_name("detached.pid")
    probe = stand_in_cli.with_name("probe")
    result = stand_in_cli.with_name("result")
    stub = stand_in_cli.with_name("detached-docker")
    _write_forking_stub(stub, ready, detach=True, probe=probe, result=result)

    try:
        elapsed = await _timeout_after_ready(DockerCli(str(stub)).call(["hang"]), ready)
        assert elapsed < 2.0

        probe.touch()
        await _wait_for_file(result, timeout=2.0)
        assert result.read_text(encoding="utf-8") == "closed"
        gc.collect()
    finally:
        _kill_recorded_child(ready)


@pytest.mark.filterwarnings("error")
async def test_timing_out_pull_kills_process_group_and_closes_pipes(stand_in_cli: Path) -> None:
    ready = stand_in_cli.with_name("pull-child.pid")
    stub = stand_in_cli.with_name("forking-pull-docker")
    _write_forking_stub(stub, ready)

    try:
        elapsed = await _timeout_after_ready(DockerCli(str(stub)).pull(KNOWN_IMAGE), ready)
        assert elapsed < 2.0

        child_pid = int(ready.read_text(encoding="utf-8"))
        await _wait_until_gone(child_pid)
        gc.collect()
    finally:
        _kill_recorded_child(ready)


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("method", ["kill", "has_image"])
async def test_timing_out_kill_and_has_image_kills_process_group(
    stand_in_cli: Path, method: str
) -> None:
    ready = stand_in_cli.with_name(f"{method}-child.pid")
    stub = stand_in_cli.with_name(f"forking-{method}-docker")
    _write_forking_stub(stub, ready)

    docker = DockerCli(str(stub))
    call = (
        docker.kill("vante-0123456789abcdef") if method == "kill" else docker.has_image(KNOWN_IMAGE)
    )

    try:
        elapsed = await _timeout_after_ready(call, ready)
        assert elapsed < 2.0

        child_pid = int(ready.read_text(encoding="utf-8"))
        await _wait_until_gone(child_pid)
        gc.collect()
    finally:
        _kill_recorded_child(ready)


@pytest.mark.filterwarnings("error")
async def test_subprocess_kill_local_kills_process_group_and_close_closes_pipes(
    stand_in_cli: Path,
) -> None:
    ready = stand_in_cli.with_name("run-child.pid")
    stub = stand_in_cli.with_name("forking-run-docker")
    _write_forking_stub(stub, ready)

    process: ContainerProcess | None = None
    try:
        process = await DockerCli(str(stub)).run(["run", "image"], stdin=b"payload")
        await _wait_for_file(ready)
        child_pid = int(ready.read_text(encoding="utf-8"))

        process.kill_local()
        await process.wait()
        await process.close()
        process = None

        await _wait_until_gone(child_pid)
        gc.collect()
    finally:
        if process is not None:
            process.kill_local()
            await process.close()
        _kill_recorded_child(ready)
