"""What a container run does with its container's stdout, stderr and captures."""

import hashlib
from pathlib import Path

import pytest
from adapter_runs import run_adapter
from container_run_support import (
    evidence_of,
    failed,
    only_run,
)
from fake_containers import FakeContainerCli, jsonl
from fake_registry import E1, FOUND_WWW, HEADER, WWW
from fake_registry import fixture_registry as registry

from vante.agent_tools import AgentToolError, AgentTools
from vante.container_runner import Completed
from vante.schema import (
    ArtifactRecord,
)
from vante.store import ArtifactRef, Store

pytestmark = pytest.mark.usefixtures("clean_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


async def test_stderr_is_kept_as_an_artifact_on_the_evidence(project: Path) -> None:
    stderr = b"[INF] Enumerating subdomains for example.com\n[INF] Found 1 subdomain\n"
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=stderr)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    evidence = await evidence_of(project, result.summary.evidence)
    sha256 = hashlib.sha256(stderr).hexdigest()
    assert evidence.artifacts == (ArtifactRef(sha256, "text/x-stderr"),)
    async with await Store.open(project) as store:
        assert store.artifact_path(sha256).read_bytes() == stderr
        with pytest.raises(AgentToolError, match="no extracted text"):
            await AgentTools(store, "acme").read_artifact(str(result.summary.evidence))


async def test_the_artifacts_the_run_declares_are_stored_with_its_stderr(project: Path) -> None:
    raw = b'{"host":"www.example.com","source":"crtsh"}\n'
    capture = ArtifactRecord(
        path="subfinder.jsonl",
        sha256=hashlib.sha256(raw).hexdigest(),
        media_type="application/x-ndjson",
    )
    containers = FakeContainerCli(
        stdout=FOUND_WWW + jsonl(capture), stderr=b"done\n", writes={"subfinder.jsonl": raw}
    )

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    evidence = await evidence_of(project, result.summary.evidence)
    assert evidence.artifacts == (
        ArtifactRef(capture.sha256, "application/x-ndjson"),
        ArtifactRef(hashlib.sha256(b"done\n").hexdigest(), "text/x-stderr"),
    )


async def test_an_empty_stderr_is_no_artifact(project: Path) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    assert (await evidence_of(project, result.summary.evidence)).artifacts == ()


async def test_a_non_zero_exit_fails_the_run_with_the_last_20_lines_of_stderr(
    project: Path,
) -> None:
    stderr = "".join(f"[ERR] problem {n}\n" for n in range(1, 26)).encode()
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=stderr, exit_status=2)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run exited with status 2; its stderr ended with:\n" + (
        "\n".join(f"  [ERR] problem {n}" for n in range(6, 26))
    )


async def test_stdout_over_64_mib_fails_the_run_and_kills_the_container(project: Path) -> None:
    containers = FakeContainerCli(stdout=jsonl(HEADER) + b"x" * 65 * 2**20, hangs=True)

    message = await failed(project, containers)

    assert message == "the subfinder adapter wrote more than 64 MiB to stdout"
    _, token = only_run(containers)
    assert containers.kills == [f"vante-{token}"]


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        (b"not json", "Invalid JSON: expected ident at line 1 column 2"),
        (b'{"kind": "entity", "ref": "x", "type": "host", "value": "a"}', "entity.type: "),
        (b"\xff\n", "it isn't UTF-8"),
        (b"", "Invalid JSON: EOF while parsing a value at line 1 column 0"),
    ],
)
async def test_a_line_that_isnt_a_contract_record_fails_the_run(
    project: Path, line: bytes, problem: str
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW + line + b"\n" + jsonl(WWW))

    message = await failed(project, containers)

    assert message.startswith(
        f"line 4 of the subfinder adapter's output isn't a contract record: {problem}"
    )


async def test_a_run_that_crashes_mid_line_reports_its_exit_not_the_cut_off_line(
    project: Path,
) -> None:
    containers = FakeContainerCli(
        stdout=jsonl(HEADER) + b'{"kind": "entity", "ref": "w',
        stderr=b"panic: runtime error\n",
        exit_status=2,
    )

    message = await failed(project, containers)

    assert message == (
        "the subfinder adapter run exited with status 2; its stderr ended with:\n"
        "  panic: runtime error"
    )


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        ("Error: first\n  Error: last  \n", "Error: last"),
        ("", "exit status 3"),
        ("  \n", "exit status 3"),
    ],
)
def test_a_completed_command_gives_its_last_stderr_line_or_its_exit_status(
    stderr: str, reason: str
) -> None:
    assert Completed(exit_status=3, stdout="", stderr=stderr).reason == reason
