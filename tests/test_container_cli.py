"""`DockerCli`, the real `ContainerCli`, against a stand-in CLI script: pytest never runs Docker.

The stand-in records its argv and stdin, answers `image inspect` for one known image, and for
`run` prints its stdin back on stdout and a line on stderr before exiting with status 3.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from vante.adapters.base import RunnerError
from vante.container_runner import DockerCli, _Subprocess

REAL_START = DockerCli._start
KNOWN_IMAGE = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32

STAND_IN = f"""#!{sys.executable}
import json, sys
from pathlib import Path

calls = Path(__file__).with_name("calls.jsonl")
stdin = sys.stdin.read() if sys.argv[1] == "run" else ""
with calls.open("a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}) + "\\n")
if sys.argv[1] == "image":
    sys.exit(0 if sys.argv[-1] == {KNOWN_IMAGE!r} else 1)
if sys.argv[1] == "run":
    sys.stdout.write(stdin)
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
    assert calls(cli)[0] == {
        "argv": ["image", "inspect", "--format", "{{.Id}}", KNOWN_IMAGE],
        "stdin": "",
    }


async def test_kill_names_the_container(cli: Path) -> None:
    await DockerCli(str(cli)).kill("vante-0123456789abcdef")

    assert calls(cli) == [{"argv": ["kill", "vante-0123456789abcdef"], "stdin": ""}]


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
