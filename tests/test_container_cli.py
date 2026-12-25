"""`DockerCli`, the real `ContainerCli`, against a stand-in CLI script: pytest never runs Docker.

The stand-in records its argv and stdin, answers `image inspect` and `pull` for one known image
only, for `run` prints its stdin back on stdout, and on stderr each `-e NAME`'s value and a
line, before exiting with status 3, and for `printenv NAME` prints that variable and a line on
stderr before exiting with status 4.
"""

import json
from pathlib import Path

import pytest
from container_cli_support import KNOWN_IMAGE, KNOWN_SIZE, REAL_START

from vante.adapters.base import RunnerError
from vante.container_runner import Completed, DockerCli, PullError

UNKNOWN_IMAGE = KNOWN_IMAGE.replace("ab", "cd")


def calls(stand_in_cli: Path) -> list[dict[str, object]]:
    lines = stand_in_cli.with_name("calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


async def test_run_passes_argv_without_a_shell_and_writes_stdin(stand_in_cli: Path) -> None:
    args = ["run", "--label", "a b; echo $HOME", "image"]

    process = await DockerCli(str(stand_in_cli)).run(args, stdin=b'{"inputs": []}')
    stdout = await process.stdout.read()
    stderr = await process.stderr.read()

    assert await process.wait() == 3
    assert stdout == b'{"inputs": []}'
    assert stderr == b"[INF] done\n"
    assert calls(stand_in_cli) == [{"argv": args, "stdin": '{"inputs": []}'}]


async def test_has_image_inspects_without_pulling(stand_in_cli: Path) -> None:
    docker = DockerCli(str(stand_in_cli))

    assert await docker.has_image(KNOWN_IMAGE)
    assert not await docker.has_image(KNOWN_IMAGE.replace("ab", "cd"))
    assert calls(stand_in_cli) == [
        {"argv": ["image", "inspect", "--format", "{{.Id}}", KNOWN_IMAGE], "stdin": ""},
        {
            "argv": ["image", "inspect", "--format", "{{.Id}}", KNOWN_IMAGE.replace("ab", "cd")],
            "stdin": "",
        },
    ]


async def test_call_runs_to_the_end_with_the_variables_added_to_the_environment(
    stand_in_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH_STAYS", "yes")

    docker = DockerCli(str(stand_in_cli))
    done = await docker.call(["printenv", "UPSTREAM_HOST"], env={"UPSTREAM_HOST": "proxy.example"})
    kept = await docker.call(["printenv", "PATH_STAYS"], env={"UPSTREAM_HOST": "proxy.example"})

    assert done == Completed(exit_status=4, stdout="proxy.example\n", stderr="[INF] printed\n")
    # Added to vante's environment, not replacing it.
    assert kept.stdout == "yes\n"
    assert calls(stand_in_cli) == [
        {"argv": ["printenv", "UPSTREAM_HOST"], "stdin": ""},
        {"argv": ["printenv", "PATH_STAYS"], "stdin": ""},
    ]


async def test_run_passes_variables_by_name_through_the_environment_not_argv(
    stand_in_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ADAPTER_PROXY", raising=False)
    docker = DockerCli(str(stand_in_cli))
    process = await docker.run(
        ["run", "-e", "ADAPTER_PROXY", "image"], stdin=b"", env={"ADAPTER_PROXY": "socks5h://x"}
    )
    await process.stdout.read()
    stderr = await process.stderr.read()
    await process.wait()

    unset = await docker.call(["printenv", "ADAPTER_PROXY"])

    assert stderr == b"ADAPTER_PROXY=socks5h://x\n[INF] done\n"
    assert calls(stand_in_cli)[0]["argv"] == ["run", "-e", "ADAPTER_PROXY", "image"]
    # Only that run's environment had it: vante's own is left alone.
    assert unset.stdout == "<unset>\n"


async def test_image_size_inspects_the_local_image_without_pulling(stand_in_cli: Path) -> None:
    docker = DockerCli(str(stand_in_cli))

    assert await docker.image_size(KNOWN_IMAGE) == KNOWN_SIZE
    assert await docker.image_size(UNKNOWN_IMAGE) is None
    assert [call["argv"] for call in calls(stand_in_cli)] == [
        ["image", "inspect", "--format", "{{.Size}}", KNOWN_IMAGE],
        ["image", "inspect", "--format", "{{.Size}}", UNKNOWN_IMAGE],
    ]


async def test_pull_pulls_the_reference_it_is_given(stand_in_cli: Path) -> None:
    await DockerCli(str(stand_in_cli)).pull(KNOWN_IMAGE)

    assert calls(stand_in_cli) == [{"argv": ["pull", KNOWN_IMAGE], "stdin": ""}]


async def test_pull_reports_the_clis_progress_line_by_line(stand_in_cli: Path) -> None:
    lines: list[str] = []

    await DockerCli(str(stand_in_cli)).pull(KNOWN_IMAGE, progress=lines.append)

    assert lines == ["ab12: Pulling fs layer", "ab12: Pull complete"]


async def test_pull_for_a_platform_passes_it_to_the_cli(stand_in_cli: Path) -> None:
    await DockerCli(str(stand_in_cli)).pull(KNOWN_IMAGE, platform="linux/amd64")

    assert calls(stand_in_cli) == [
        {"argv": ["pull", "--platform", "linux/amd64", KNOWN_IMAGE], "stdin": ""}
    ]


async def test_a_failed_pull_is_an_error_with_the_cli_s_message(stand_in_cli: Path) -> None:
    with pytest.raises(PullError) as error:
        await DockerCli(str(stand_in_cli)).pull(UNKNOWN_IMAGE)

    assert str(error.value) == (
        f"pulling {UNKNOWN_IMAGE} failed with status 1:\n"
        "  Error response from daemon: manifest unknown"
    )


async def test_kill_names_the_container(stand_in_cli: Path) -> None:
    await DockerCli(str(stand_in_cli)).kill("vante-0123456789abcdef")

    assert calls(stand_in_cli) == [{"argv": ["kill", "vante-0123456789abcdef"], "stdin": ""}]


async def test_a_container_cli_that_isnt_installed_is_refused_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DockerCli, "_start", REAL_START)
    missing = str(tmp_path / "no-such-docker")

    with pytest.raises(RunnerError, match="isn't installed or isn't on PATH"):
        await DockerCli(missing).has_image(KNOWN_IMAGE)
