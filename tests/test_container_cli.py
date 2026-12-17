"""`DockerCli`, the real `ContainerCli`, against a stand-in CLI script: pytest never runs Docker.

The stand-in records its argv and stdin, answers `image inspect` and `pull` for one known image
only, for `run` prints its stdin back on stdout, and on stderr each `-e NAME`'s value and a
line, before exiting with status 3, and for `printenv NAME` prints that variable and a line on
stderr before exiting with status 4.
"""

import asyncio
import contextlib
import json
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from vante.adapters.base import RunnerError
from vante.container_runner import Completed, DockerCli, PullError, _Subprocess

REAL_START = DockerCli._start
KNOWN_IMAGE = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
KNOWN_SIZE = 42_123_456
UNKNOWN_IMAGE = KNOWN_IMAGE.replace("ab", "cd")

STAND_IN = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

calls = Path(__file__).with_name("calls.jsonl")
stdin = sys.stdin.read() if sys.argv[1] == "run" else ""
with calls.open("a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}) + "\\n")
if sys.argv[1] == "printenv":
    print(os.environ.get(sys.argv[2], "<unset>"))
    sys.stderr.write("[INF] printed\\n")
    sys.exit(4)
known = sys.argv[-1] == {KNOWN_IMAGE!r}
if sys.argv[1] == "image":
    if known and "{{{{.Size}}}}" in sys.argv:
        print({KNOWN_SIZE})
    sys.exit(0 if known else 1)
if sys.argv[1] == "pull":
    if known:
        print("ab12: Pulling fs layer", flush=True)
        print("ab12: Pull complete", flush=True)
    if not known:
        print("Error response from daemon: manifest unknown", file=sys.stderr)
    sys.exit(0 if known else 1)
if sys.argv[1] == "run":
    sys.stdout.write(stdin)
    for flag, name in zip(sys.argv, sys.argv[1:]):
        if flag == "-e":
            sys.stderr.write(f"{{name}}={{os.environ.get(name, '<unset>')}}\\n")
    sys.stderr.write("[INF] done\\n")
    sys.exit(3)
"""


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(DockerCli, "_start", REAL_START)
    script = tmp_path / "docker"
    script.write_text(STAND_IN, encoding="utf-8")
    script.chmod(0o755)
    return script


def calls(cli: Path) -> list[dict[str, object]]:
    lines = cli.with_name("calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


async def test_run_passes_argv_without_a_shell_and_writes_stdin(cli: Path) -> None:
    args = ["run", "--label", "a b; echo $HOME", "image"]

    process = await DockerCli(str(cli)).run(args, stdin=b'{"inputs": []}')
    stdout = await process.stdout.read()
    stderr = await process.stderr.read()

    assert await process.wait() == 3
    assert stdout == b'{"inputs": []}'
    assert stderr == b"[INF] done\n"
    assert calls(cli) == [{"argv": args, "stdin": '{"inputs": []}'}]


async def test_has_image_inspects_without_pulling(cli: Path) -> None:
    docker = DockerCli(str(cli))

    assert await docker.has_image(KNOWN_IMAGE)
    assert not await docker.has_image(KNOWN_IMAGE.replace("ab", "cd"))
    assert calls(cli) == [
        {"argv": ["image", "inspect", "--format", "{{.Id}}", KNOWN_IMAGE], "stdin": ""},
        {
            "argv": ["image", "inspect", "--format", "{{.Id}}", KNOWN_IMAGE.replace("ab", "cd")],
            "stdin": "",
        },
    ]


async def test_call_runs_to_the_end_with_the_variables_added_to_the_environment(
    cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH_STAYS", "yes")

    docker = DockerCli(str(cli))
    done = await docker.call(["printenv", "UPSTREAM_HOST"], env={"UPSTREAM_HOST": "proxy.example"})
    kept = await docker.call(["printenv", "PATH_STAYS"], env={"UPSTREAM_HOST": "proxy.example"})

    assert done == Completed(exit_status=4, stdout="proxy.example\n", stderr="[INF] printed\n")
    # Added to vante's environment, not replacing it.
    assert kept.stdout == "yes\n"
    assert calls(cli) == [
        {"argv": ["printenv", "UPSTREAM_HOST"], "stdin": ""},
        {"argv": ["printenv", "PATH_STAYS"], "stdin": ""},
    ]


async def test_run_passes_variables_by_name_through_the_environment_not_argv(
    cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ADAPTER_PROXY", raising=False)
    docker = DockerCli(str(cli))
    process = await docker.run(
        ["run", "-e", "ADAPTER_PROXY", "image"], stdin=b"", env={"ADAPTER_PROXY": "socks5h://x"}
    )
    await process.stdout.read()
    stderr = await process.stderr.read()
    await process.wait()

    unset = await docker.call(["printenv", "ADAPTER_PROXY"])

    assert stderr == b"ADAPTER_PROXY=socks5h://x\n[INF] done\n"
    assert calls(cli)[0]["argv"] == ["run", "-e", "ADAPTER_PROXY", "image"]
    # Only that run's environment had it: vante's own is left alone.
    assert unset.stdout == "<unset>\n"


async def test_image_size_inspects_the_local_image_without_pulling(cli: Path) -> None:
    docker = DockerCli(str(cli))

    assert await docker.image_size(KNOWN_IMAGE) == KNOWN_SIZE
    assert await docker.image_size(UNKNOWN_IMAGE) is None
    assert [call["argv"] for call in calls(cli)] == [
        ["image", "inspect", "--format", "{{.Size}}", KNOWN_IMAGE],
        ["image", "inspect", "--format", "{{.Size}}", UNKNOWN_IMAGE],
    ]


async def test_pull_pulls_the_reference_it_is_given(cli: Path) -> None:
    await DockerCli(str(cli)).pull(KNOWN_IMAGE)

    assert calls(cli) == [{"argv": ["pull", KNOWN_IMAGE], "stdin": ""}]


async def test_pull_reports_the_clis_progress_line_by_line(cli: Path) -> None:
    lines: list[str] = []

    await DockerCli(str(cli)).pull(KNOWN_IMAGE, progress=lines.append)

    assert lines == ["ab12: Pulling fs layer", "ab12: Pull complete"]


async def test_pull_for_a_platform_passes_it_to_the_cli(cli: Path) -> None:
    await DockerCli(str(cli)).pull(KNOWN_IMAGE, platform="linux/amd64")

    assert calls(cli) == [{"argv": ["pull", "--platform", "linux/amd64", KNOWN_IMAGE], "stdin": ""}]


async def test_a_failed_pull_is_an_error_with_the_cli_s_message(cli: Path) -> None:
    with pytest.raises(PullError) as error:
        await DockerCli(str(cli)).pull(UNKNOWN_IMAGE)

    assert str(error.value) == (
        f"pulling {UNKNOWN_IMAGE} failed with status 1:\n"
        "  Error response from daemon: manifest unknown"
    )


async def test_kill_names_the_container(cli: Path) -> None:
    await DockerCli(str(cli)).kill("vante-0123456789abcdef")

    assert calls(cli) == [{"argv": ["kill", "vante-0123456789abcdef"], "stdin": ""}]


async def test_cancelling_kill_terminates_and_reaps_the_subprocess(
    cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = cli.with_name("kill.pid")
    stalled = cli.with_name("stalled-docker")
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


async def test_a_container_cli_that_isnt_installed_is_refused_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DockerCli, "_start", REAL_START)
    missing = str(tmp_path / "no-such-docker")

    with pytest.raises(RunnerError, match="isn't installed or isn't on PATH"):
        await DockerCli(missing).has_image(KNOWN_IMAGE)


async def test_timeout_during_wait_does_not_poison_reaping_subprocess(
    cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    original_write = _Subprocess._write

    async def slow_write(writer: asyncio.StreamWriter, data: bytes) -> None:
        await gate.wait()
        await original_write(writer, data)

    monkeypatch.setattr(_Subprocess, "_write", staticmethod(slow_write))

    # A script that exits immediately without waiting on stdin so `_process.wait()` returns
    # while `_stdin` is still blocked on `gate`.
    quick = cli.with_name("quick-docker")
    quick.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(7)\n", encoding="utf-8")
    quick.chmod(0o755)

    process = await DockerCli(str(quick)).run(["run", "image"], stdin=b"payload")
    assert isinstance(process, _Subprocess)
    # Wait for the child to exit so `process.wait()` reaches `await self._stdin`.
    assert await process._process.wait() == 7

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.02):
            await process.wait()

    gate.set()
    assert await process.wait() == 7
    assert process._process.stdin is not None
    assert process._process.stdin.is_closing()
