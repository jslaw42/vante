"""The container runner: a container adapter run through `run_adapter`, with a fake container CLI.

pytest never runs Docker (ADR-0020): `FakeContainerCli` records the argv and replays a canned
run. The fixture registry pins `subfinder` (version 2.6.7) and has `holehe` unpinned.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import override

import httpx2
import pytest
from fake_containers import FakeContainerCli, FakeRun, jsonl
from pydantic import JsonValue

from vante import container_runner
from vante.adapters.base import (
    AdapterManifest,
    AdapterRunError,
    AdapterScope,
    RunContext,
    RunnerError,
)
from vante.adapters.registry import ContainerAdapter, NativeAdapter, Registry, load_registry
from vante.agent_tools import AgentToolError, AgentTools
from vante.container_runner import Completed, DaemonAnswer, remove_stale
from vante.ingest import IngestError
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    AdapterInfo,
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
)
from vante.store import AdapterRun, ArtifactRef, Snapshot, Store

E1 = VanteId.parse("e1")
ROOT = Path(__file__).parents[1]
REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
DIGEST = "sha256:" + "ab" * 32
IMAGE = f"ghcr.io/jslaw42/vante-adapter-subfinder@{DIGEST}"

HEADER = HeaderRecord(
    contract_version="1.1", adapter=AdapterInfo(name="subfinder", version="2.6.7")
)
WWW = EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.example.com")
WWW_UNDER_INPUT = RelationRecord(
    type=RelationType.SUBDOMAIN_OF, source=RefEndpoint(ref="www"), target=IdEndpoint(id=E1)
)
FOUND_WWW = jsonl(HEADER, WWW, WWW_UNDER_INPUT)


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or developer `VANTE_*` variables."""
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    directory = await init_project(tmp_path / "case")
    await new_investigation(directory, "acme", ["domain:example.com"])
    return directory


def registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def test_a_container_run_stores_its_records_on_evidence_with_the_image_digest(
    project: Path,
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    assert [(e.type, e.value) for e in result.new_entities] == [
        (EntityType.DOMAIN, "www.example.com")
    ]
    evidence = await evidence_of(project, result.summary.evidence)
    assert evidence.adapter == "subfinder"
    assert evidence.adapter_version == "2.6.7"
    assert evidence.image_digest == DIGEST
    assert evidence.exit_status == 0
    assert evidence.egress == "direct"
    assert evidence.endpoint is None


class _Lease(str):
    """Matches the `vante.expires=<unix time>` label of a run, whatever its time. A `str`, so
    Python asks it first when it is compared with one."""

    __slots__ = ()

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and re.fullmatch(r"vante\.expires=[0-9]+", other) is not None

    @override
    def __hash__(self) -> int:
        return 0


LEASE = _Lease("vante.expires=<unix time>")


def hardened_run(token: str, user: str = f"{os.getuid()}:{os.getgid()}") -> list[str]:
    """ADR-0020's `docker run` flags up to `--user`, for the container `vante-<token>`."""
    return [
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--name",
        f"vante-{token}",
        "--label",
        f"vante.run={token}",
        "--label",
        LEASE,
        "--read-only",
        "--tmpfs",
        # The container's /tmp, sized at the manifest's 64m, in bytes.
        "/tmp:rw,nosuid,nodev,size=67108864",  # noqa: S108
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        user,
    ]


CLEARED_PROXY_ARGS = [
    "-e",
    "HTTP_PROXY=",
    "-e",
    "HTTPS_PROXY=",
    "-e",
    "ALL_PROXY=",
    "-e",
    "NO_PROXY=",
    "-e",
    "http_proxy=",
    "-e",
    "https_proxy=",
    "-e",
    "all_proxy=",
    "-e",
    "no_proxy=",
]


def only_run(containers: FakeContainerCli) -> tuple[FakeRun, str]:
    """The one run vante started, and its token."""
    [run] = containers.runs
    return run, run.args[run.args.index("--name") + 1].removeprefix("vante-")


async def test_the_container_runs_with_exactly_the_hardening_flags_and_the_manifests_limits(
    project: Path,
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, token = only_run(containers)
    assert re.fullmatch(r"[0-9a-f]{16}", token)
    assert run.run_dir == project.resolve() / "artifacts" / ".runs" / token
    assert list(run.args) == [
        *hardened_run(token),
        "--pids-limit",
        "128",
        "--memory",
        "536870912",
        "--cpus",
        "1.5",
        "--mount",
        f"type=bind,src={run.run_dir},dst=/artifacts",
        "--network",
        "bridge",
        *CLEARED_PROXY_ARGS,
        IMAGE,
    ]
    assert not run.run_dir.exists()


def write_config(tmp_path: Path, text: str) -> None:
    config = tmp_path / "xdg" / "vante" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(text, encoding="utf-8")


async def test_config_overrides_the_manifests_limits_and_appends_the_extra_args(
    project: Path, tmp_path: Path
) -> None:
    write_config(
        tmp_path,
        """
[container]
extra_args = ["--runtime", "runsc", "--ulimit=nofile=1024"]

[adapters.subfinder.limits]
memory = "1.5g"
pids = 64
""",
    )
    # The investigation's layer wins over the global one, per field.
    (project / "investigations" / "acme" / "vante.toml").write_text(
        '[adapters.subfinder.limits]\ncpus = 0.5\ntmpfs_size = "1.5g"\n', encoding="utf-8"
    )
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, _ = only_run(containers)
    tmpfs = run.args.index("--tmpfs") + 1
    # tmpfs and --memory get whole bytes, which the kernel's tmpfs size= takes as they are.
    assert run.args[tmpfs] == "/tmp:rw,nosuid,nodev,size=1610612736"  # noqa: S108
    assert list(run.args[run.args.index("--pids-limit") :]) == [
        "--pids-limit",
        "64",
        "--memory",
        "1610612736",
        "--cpus",
        "0.5",
        "--mount",
        f"type=bind,src={run.run_dir},dst=/artifacts",
        "--network",
        "bridge",
        *CLEARED_PROXY_ARGS,
        "--runtime",
        "runsc",
        "--ulimit=nofile=1024",
        IMAGE,
    ]


@pytest.mark.parametrize("cli", ["podman", "/opt/podman/bin/podman"])
async def test_under_podman_the_container_keeps_the_analysts_uid_with_keep_id(
    project: Path, monkeypatch: pytest.MonkeyPatch, cli: str
) -> None:
    monkeypatch.setenv("VANTE_CONTAINER__CLI", cli)
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, token = only_run(containers)
    user = run.args.index("--user")
    assert list(run.args[: user + 3]) == [*hardened_run(token), "--userns=keep-id"]


async def test_stdin_carries_the_adapter_input_with_the_runs_entities(project: Path) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, _ = only_run(containers)
    assert json.loads(run.stdin) == {
        "contract_version": "1.3",
        "subject_hosts": ["example.com"],
        "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
        # Fixture manifest timeout is 300 s; minus 10% (30 s) shutdown margin gives 270 s.
        "settings": {"timeout_seconds": 270},
    }


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (900, 840),  # margin caps at 60 s
        (600, 540),
        (60, 54),
        (0.5, 1),  # tiny timeouts clamp to 1 s
    ],
)
async def test_stdin_timeout_seconds_reflects_overridden_timeout_limit(
    project: Path, configured: float, expected: int
) -> None:
    (project / "vante.toml").write_text(
        f"[adapters.subfinder.limits]\ntimeout = {configured}\n", encoding="utf-8"
    )
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, _ = only_run(containers)
    assert json.loads(run.stdin)["settings"]["timeout_seconds"] == expected


async def evidence_of(project: Path, evidence: VanteId) -> AdapterRun:
    async with await Store.open(project) as store:
        record = (await store.get_evidence(evidence)).record
    assert isinstance(record, AdapterRun)
    return record


async def test_the_recorded_command_leaves_out_the_run_directory_uid_and_network(
    project: Path,
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    run, token = only_run(containers)
    evidence = await evidence_of(project, result.summary.evidence)
    lease = run.args[run.args.index(f"vante.run={token}") + 2]
    assert evidence.command == (
        f"docker run --rm -i --pull never --name vante-{token} --label vante.run={token} "
        f"--label {lease} --read-only --tmpfs /tmp:rw,nosuid,nodev,size=67108864 --cap-drop ALL "
        "--security-opt no-new-privileges --user '<uid>:<gid>' --pids-limit 128 "
        "--memory 536870912 --cpus 1.5 --mount 'type=bind,src=<artifacts>,dst=/artifacts' "
        "--network '<egress-network>' "
        "-e HTTP_PROXY= -e HTTPS_PROXY= -e ALL_PROXY= -e NO_PROXY= "
        "-e http_proxy= -e https_proxy= -e all_proxy= -e no_proxy= "
        f"{IMAGE}"
    )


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


def no_run_directories(project: Path) -> bool:
    runs = project / "artifacts" / ".runs"
    return not runs.exists() or not any(runs.iterdir())


async def failed(
    project: Path, containers: FakeContainerCli, error: type[Exception] = AdapterRunError
) -> str:
    """Run what must fail; check nothing was stored, no run directory is left, and return
    the message."""
    before = await snapshot(project)
    with pytest.raises(error) as caught:
        async with asyncio.timeout(5):  # a run that never ends would hang the tests
            await run_adapter(
                project, "subfinder", E1, "acme", registry=registry(), containers=containers
            )
    assert await snapshot(project) == before
    assert no_run_directories(project)
    return str(caught.value)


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
    monkeypatch.setattr(container_runner, "_KILL_RETRY_INTERVAL", 0.01)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True, ignore_kills=1)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert containers.kills == [f"vante-{token}", f"vante-{token}"]
    assert not run.run_dir.exists()


async def test_kill_stops_retrying_at_its_deadline_instead_of_hanging_forever(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(container_runner, "_KILL_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(container_runner, "_KILL_DEADLINE", 0.04)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True, ignore_kills=100)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert len(containers.kills) >= 2
    assert all(name == f"vante-{token}" for name in containers.kills)
    assert not run.run_dir.exists()


async def test_kill_bounds_a_stalled_kill_cli_by_its_deadline_and_removes_run_dir(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(container_runner, "_KILL_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(container_runner, "_KILL_DEADLINE", 0.04)
    (project / "vante.toml").write_text("[adapters.subfinder.limits]\ntimeout = 0.05\n")
    containers = FakeContainerCli(stdout=jsonl(HEADER, WWW), hangs=True, kill_hangs=True)

    message = await failed(project, containers)

    assert message == "the subfinder adapter run timed out after 0.05 s"
    run, token = only_run(containers)
    assert containers.kills == [f"vante-{token}"]
    assert not run.run_dir.exists()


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


async def test_a_missing_image_is_refused_with_a_hint_to_pull_it(project: Path) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={IMAGE})

    message = await failed(project, containers, RunnerError)

    assert message == "the subfinder image isn't present locally; run `vante tools pull subfinder`"
    assert containers.inspected == [IMAGE]
    assert containers.runs == []


async def test_vante_refuses_to_run_a_container_as_root(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 0)
    containers = FakeContainerCli(stdout=FOUND_WWW)

    message = await failed(project, containers, RunnerError)

    assert message == (
        "vante won't run the subfinder container as root (UID 0); run vante as your own user"
    )
    assert containers.runs == []


async def test_a_project_the_runtime_cant_mount_fails_with_a_hint_to_move_or_share_it(
    project: Path,
) -> None:
    def unshared(run: FakeRun) -> bytes:
        # What Docker says when Colima's VM doesn't share the project's path.
        return (
            "docker: Error response from daemon: invalid mount config for type "
            f'"bind": bind source path does not exist: {run.run_dir}\n'
        ).encode()

    containers = FakeContainerCli(stderr=unshared, exit_status=125)

    message = await failed(project, containers)

    run, _ = only_run(containers)
    assert message.startswith(
        f"docker couldn't mount the run directory {run.run_dir} into the subfinder container. "
        "If your runtime runs in a VM (Colima, Lima), it shares only some host paths, usually "
        "your home directory: move the project there, or share its path with the VM; "
        "its stderr ended with:\n  docker: Error response from daemon: "
    )


async def test_a_project_path_with_a_comma_stays_one_mount_field(tmp_path: Path) -> None:
    directory = await init_project(tmp_path / "acme, inc")
    await new_investigation(directory, "acme", ["domain:example.com"])
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(
        directory, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    run, _ = only_run(containers)
    assert run.args[run.args.index("--mount") + 1] == (
        f'type=bind,"src={run.run_dir}",dst=/artifacts'
    )
    assert "acme, inc" in str(run.run_dir)


async def test_a_project_path_with_a_double_quote_stays_one_mount_field(tmp_path: Path) -> None:
    directory = await init_project(tmp_path / 'acme "inc"')
    await new_investigation(directory, "acme", ["domain:example.com"])
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(
        directory, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    run, _ = only_run(containers)
    escaped = str(run.run_dir).replace('"', '""')
    assert run.args[run.args.index("--mount") + 1] == (f'type=bind,"src={escaped}",dst=/artifacts')
    assert 'acme "inc"' in str(run.run_dir)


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


async def test_an_unproxyable_container_adapter_gets_the_direct_pin_hint_under_a_proxy_profile(
    project: Path, tmp_path: Path
) -> None:
    write_config(
        tmp_path,
        '[egress]\nprofile = "tor"\n[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n',
    )
    adapters_dir = tmp_path / "adapters"
    manifest = adapters_dir / "subfinder" / "manifest.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        (REGISTRY_FIXTURES / "adapters" / "subfinder" / "manifest.toml")
        .read_text(encoding="utf-8")
        .replace("proxy = true", "proxy = false"),
        encoding="utf-8",
    )
    unproxyable = load_registry(adapters_dir=adapters_dir, lock=REGISTRY_FIXTURES / "images.lock")
    containers = FakeContainerCli(stdout=FOUND_WWW)

    with pytest.raises(RunnerError) as caught:
        await run_adapter(
            project, "subfinder", E1, "acme", registry=unproxyable, containers=containers
        )

    assert '[egress.adapters] subfinder = "direct"' in str(caught.value)
    assert containers.runs == []


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "http_proxy", "ALL_PROXY"])
async def test_a_proxy_in_the_environment_refuses_a_direct_container_run(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # The guard against host proxy variables stays under direct for container runs too (ADR-0021).
    monkeypatch.setenv(name, "http://proxy.example:3128")
    containers = FakeContainerCli(stdout=FOUND_WWW)

    message = await failed(project, containers, RunnerError)

    assert name in message
    assert "direct" in message
    assert containers.runs == []


async def test_a_direct_pin_lets_a_container_adapter_run_in_a_proxied_investigation(
    project: Path, tmp_path: Path
) -> None:
    write_config(tmp_path, '[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n')
    (project / "vante.toml").write_text(
        '[egress.adapters]\nsubfinder = "direct"\n', encoding="utf-8"
    )
    (project / "investigations" / "acme" / "vante.toml").write_text(
        '[egress]\nprofile = "tor"\n', encoding="utf-8"
    )
    containers = FakeContainerCli(stdout=FOUND_WWW)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    assert (await evidence_of(project, result.summary.evidence)).egress == "direct"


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


# Proxied runs: the egress network and the egress forwarder (ADR-0021).

FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "11" * 32
TOR = '[egress]\nprofile = "tor"\n[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Which OS vante runs on, so the tests don't depend on the machine running them."""

    def on(platform: str) -> None:
        monkeypatch.setattr(sys, "platform", platform)

    on("darwin")
    return on


def tokens(containers: FakeContainerCli) -> str:
    """The token of the one run vante started."""
    _, token = only_run(containers)
    return token


def forwarder_run(token: str, *extra: str) -> tuple[str, ...]:
    """The forwarder's hardened `docker run -d` on the egress network."""
    return (
        "run",
        "-d",
        "--rm",
        "--pull",
        "never",
        "--name",
        f"vante-forwarder-{token}",
        "--label",
        f"vante.run={token}",
        "--label",
        LEASE,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=16777216",  # noqa: S108
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--pids-limit",
        "64",
        "--memory",
        "67108864",
        "--cpus",
        "0.5",
        "--network",
        f"vante-egress-{token}",
        *extra,
        "-e",
        "UPSTREAM_HOST",
        "-e",
        "UPSTREAM_PORT",
        FORWARDER,
    )


STALE_CLEANUP = [
    (
        "ps",
        "-a",
        "--filter",
        "label=vante.run",
        "--format",
        '{{.Names}}\t{{.Label "vante.expires"}}',
    ),
    (
        "network",
        "ls",
        "--filter",
        "label=vante.run",
        "--format",
        '{{.Name}}\t{{.Label "vante.expires"}}',
    ),
]


def proxied_setup(token: str, *forwarder_extra: str) -> list[tuple[str, ...]]:
    """What a proxied run does before the tool starts, after the image checks."""
    return [
        *STALE_CLEANUP,
        (
            "network",
            "create",
            "--internal",
            "-o",
            "com.docker.network.bridge.gateway_mode_ipv4=isolated",
            "-o",
            "com.docker.network.bridge.gateway_mode_ipv6=isolated",
            "--label",
            f"vante.run={token}",
            "--label",
            LEASE,
            f"vante-egress-{token}",
        ),
        ("network", "inspect", "--format", "{{json .IPAM.Config}}", f"vante-egress-{token}"),
        forwarder_run(token, *forwarder_extra),
        ("network", "connect", "bridge", f"vante-forwarder-{token}"),
        (
            "inspect",
            "--format",
            f'{{{{(index .NetworkSettings.Networks "vante-egress-{token}").IPAddress}}}}',
            f"vante-forwarder-{token}",
        ),
        (
            "exec",
            f"vante-forwarder-{token}",
            "python3",
            "-I",
            "-B",
            "/opt/vante/forwarder.py",
            "--probe",
        ),
    ]


def teardown(token: str) -> list[tuple[str, ...]]:
    """What every proxied run does last, however it ends."""
    return [
        ("rm", "-f", f"vante-forwarder-{token}", f"vante-{token}"),
        ("network", "rm", f"vante-egress-{token}"),
    ]


def image_checks() -> list[tuple[str, ...]]:
    return [
        ("image", "inspect", "--format", "{{.Id}}", IMAGE),
        ("image", "inspect", "--format", "{{.Id}}", FORWARDER),
    ]


async def test_a_proxied_run_goes_through_an_internal_network_and_the_egress_forwarder(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, token = only_run(containers)
    assert containers.log == [
        *image_checks(),
        *proxied_setup(token),
        run.args,
        *teardown(token),
    ]
    assert list(run.args[run.args.index("--network") :]) == [
        "--network",
        f"vante-egress-{token}",
        "--dns",
        "127.0.0.1",
        *CLEARED_PROXY_ARGS,
        "-e",
        "ADAPTER_PROXY",
        IMAGE,
    ]
    assert not run.run_dir.exists()


async def test_adapter_proxy_points_at_the_forwarder_and_its_value_stays_out_of_argv_and_evidence(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(
        tmp_path,
        '[egress]\nprofile = "corp"\n'
        '[egress.profiles.corp]\nurl = "http://analyst:s%40cret@proxy.corp.example:3128"\n',
    )
    containers = FakeContainerCli(stdout=FOUND_WWW, forwarder_ip="10.89.0.7")

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    run, _ = only_run(containers)
    assert run.env == {"ADAPTER_PROXY": "http://analyst:s%40cret@10.89.0.7:1080"}
    [forwarder] = [c for c in containers.calls if c.args[:2] == ("run", "-d")]
    assert forwarder.env == {"UPSTREAM_HOST": "proxy.corp.example", "UPSTREAM_PORT": "3128"}
    everything = " ".join(arg for command in containers.log for arg in command)
    for secret in ("s%40cret", "s@cret", "proxy.corp.example", "3128", "10.89.0.7"):
        assert secret not in everything
    evidence = await evidence_of(project, result.summary.evidence)
    assert evidence.egress == "corp (http)"
    assert " --network '<egress-network>' --dns 127.0.0.1 " in evidence.command
    assert evidence.command.endswith(f" -e no_proxy= -e ADAPTER_PROXY {IMAGE}")
    for secret in ("s%40cret", "analyst", "proxy.corp.example", "3128", "10.89.0.7"):
        assert secret not in evidence.command


@pytest.mark.parametrize(
    "url", ["socks5h://127.0.0.1:9050", "socks5h://localhost:9050", "socks5h://[::1]:9050"]
)
async def test_a_loopback_proxy_is_rewritten_to_the_host_alias_for_the_forwarder_only(
    project: Path, tmp_path: Path, host: Callable[[str], None], url: str
) -> None:
    write_config(tmp_path, f'[egress]\nprofile = "tor"\n[egress.profiles.tor]\nurl = "{url}"\n')
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, _ = only_run(containers)
    [forwarder] = [c for c in containers.calls if c.args[:2] == ("run", "-d")]
    assert forwarder.env == {"UPSTREAM_HOST": "host.docker.internal", "UPSTREAM_PORT": "9050"}
    assert run.env == {"ADAPTER_PROXY": "socks5h://172.30.0.2:1080"}
    # Docker Desktop, OrbStack and Colima resolve the alias themselves: no --add-host, no info.
    assert "--add-host" not in forwarder.args
    assert not [c for c in containers.calls if c.args[0] == "info"]


async def test_on_a_native_linux_daemon_the_forwarder_maps_the_host_alias_to_the_gateway(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    host("linux")
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, daemon="Ubuntu 24.04.1 LTS\tci-runner")

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    run, token = only_run(containers)
    assert containers.log == [
        *image_checks(),
        *STALE_CLEANUP,
        *proxied_setup(token)[2:4],
        ("info", "--format", "{{.OperatingSystem}}\t{{.Name}}"),
        forwarder_run(token, "--add-host", "host.docker.internal:host-gateway"),
        *proxied_setup(token)[5:],
        run.args,
        *teardown(token),
    ]


@pytest.mark.parametrize(
    ("daemon", "cli"),
    [
        ("Docker Desktop\tdocker-desktop", "docker"),
        ("Ubuntu 24.04.1 LTS\tcolima", "docker"),
        ("Ubuntu 24.04.1 LTS\tcolima-work", "docker"),
        ("Alpine Linux v3.20\tlima-rancher-desktop", "docker"),
    ],
)
async def test_a_linux_host_whose_daemon_runs_in_a_vm_gets_no_gateway_mapping(
    project: Path, tmp_path: Path, host: Callable[[str], None], daemon: str, cli: str
) -> None:
    host("linux")
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, daemon=daemon)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    [forwarder] = [c for c in containers.calls if c.args[:2] == ("run", "-d")]
    assert "--add-host" not in forwarder.args


async def test_podman_on_linux_is_native_without_asking_docker_info(
    project: Path, tmp_path: Path, host: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    host("linux")
    monkeypatch.setenv("VANTE_CONTAINER__CLI", "podman")
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW)

    await run_adapter(project, "subfinder", E1, "acme", registry=registry(), containers=containers)

    [forwarder] = [c for c in containers.calls if c.args[:2] == ("run", "-d")]
    assert forwarder.args[forwarder.args.index("--add-host") + 1] == (
        "host.docker.internal:host-gateway"
    )
    assert "--userns=keep-id" in forwarder.args
    assert not [c for c in containers.calls if c.args[0] == "info"]


async def test_a_proxy_the_forwarder_cant_reach_refuses_the_run_and_removes_the_forwarder(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(
        tmp_path,
        '[egress]\nprofile = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://user:hunter2@127.0.0.1:9050"\n',
    )
    probe = Completed(exit_status=1, stdout="", stderr="upstream unreachable: Connection refused\n")
    containers = FakeContainerCli(stdout=FOUND_WWW, results={"exec": probe})

    message = await failed(project, containers, RunnerError)

    assert message == (
        "the egress profile tor can't reach its proxy socks5h://***@127.0.0.1:9050 from the "
        "egress forwarder (upstream unreachable: Connection refused); the run is refused "
        "rather than sent direct"
    )
    assert containers.runs == []
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log == [*image_checks(), *proxied_setup(token), *teardown(token)]


async def test_on_native_linux_an_unreachable_loopback_proxy_gets_advice_to_bind_the_bridge(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    host("linux")
    write_config(tmp_path, TOR)
    probe = Completed(exit_status=1, stdout="", stderr="upstream unreachable: timed out\n")
    containers = FakeContainerCli(
        stdout=FOUND_WWW, daemon="Ubuntu 24.04.1 LTS\tci-runner", results={"exec": probe}
    )

    message = await failed(project, containers, RunnerError)

    assert message.startswith("the egress profile tor can't reach its proxy ")
    assert message.endswith(
        "bind it on the bridge too, for example `SocksPort 172.17.0.1:9050` for Tor"
    )
    assert containers.runs == []


async def test_a_forwarder_that_wont_start_refuses_the_run_and_still_removes_the_network(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    refused = Completed(exit_status=125, stdout="", stderr="docker: Error response: no space\n")
    containers = FakeContainerCli(stdout=FOUND_WWW, results={"run": refused})

    message = await failed(project, containers, RunnerError)

    assert message == (
        "vante couldn't start the egress forwarder (exit status 125):\n"
        "  docker: Error response: no space"
    )
    assert containers.runs == []
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log[-2:] == teardown(token)


async def test_a_missing_forwarder_image_is_refused_with_a_hint_to_pull_it(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={FORWARDER})

    message = await failed(project, containers, RunnerError)

    assert message == (
        "the egress forwarder image isn't present locally; run `vante tools pull egress-forwarder`"
    )
    assert containers.log == image_checks()


async def test_an_unpinned_forwarder_refuses_a_proxied_run(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    lock = tmp_path / "images.lock"
    lock.write_text(
        "\n".join(
            line
            for line in (REGISTRY_FIXTURES / "images.lock").read_text().splitlines()
            if not line.startswith("egress-forwarder")
        ),
        encoding="utf-8",
    )
    unpinned = load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)
    containers = FakeContainerCli(stdout=FOUND_WWW)

    with pytest.raises(RunnerError) as caught:
        await run_adapter(
            project, "subfinder", E1, "acme", registry=unpinned, containers=containers
        )

    assert str(caught.value) == (
        "images.lock pins no egress forwarder image, so vante can't run subfinder under the "
        "egress profile tor"
    )
    assert containers.runs == []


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
    import httpx2
    from test_adapters_dns import RESOLVER, replay_fixtures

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
    reg = registry()

    tasks = [
        asyncio.create_task(
            run_adapter(project, "subfinder", E1, "acme", registry=reg, containers=containers)
        )
        for _ in range(5)
    ]
    await asyncio.wait_for(two_running.wait(), timeout=2.0)
    # Give other tasks a chance to slip past if there were no cap.
    await asyncio.sleep(0.02)
    assert active == 2
    assert peak == 2

    # Native runs do not consume container slots even while the container cap is saturated.
    dns_result = await asyncio.wait_for(
        run_adapter(
            project,
            "dns",
            E1,
            "acme",
            transport=httpx2.MockTransport(replay_fixtures),
            registry=reg,
        ),
        timeout=2.0,
    )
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
    monkeypatch.setattr(container_runner, "_CLEANUP_DEADLINE", 0.05)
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


async def test_a_forwarder_without_an_address_on_the_egress_network_refuses_the_run(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, forwarder_ip="")

    message = await failed(project, containers, RunnerError)

    assert message == "vante couldn't find the egress forwarder's address on the egress network"
    assert containers.runs == []
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log[-2:] == teardown(token)


@pytest.mark.parametrize(
    "config",
    [
        '[{"Subnet":"192.168.97.0/24","Gateway":"192.168.97.1"}]',
        '[{"Subnet":"192.168.97.0/24"},{"Subnet":"fd07::/64","Gateway":"fd07::1"}]',
    ],
)
async def test_an_egress_network_that_keeps_a_gateway_to_the_host_refuses_the_run(
    project: Path, tmp_path: Path, host: Callable[[str], None], config: str
) -> None:
    # A gateway is an address on the host itself: the tool could reach host services
    # through it without the forwarder, for example a DNS resolver listening on 0.0.0.0.
    write_config(tmp_path, TOR)
    inspected = Completed(exit_status=0, stdout=config + "\n", stderr="")
    containers = FakeContainerCli(stdout=FOUND_WWW, results={"network inspect": inspected})

    message = await failed(project, containers, RunnerError)

    assert message == (
        "the egress network keeps a gateway to the host, so the tool could bypass the egress "
        "forwarder; proxied container runs need a runtime that isolates the gateway "
        "(Docker 28 or later)"
    )
    assert containers.runs == []
    assert not [c for c in containers.calls if c.args[:2] == ("run", "-d")]
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log[-2:] == teardown(token)


@pytest.mark.parametrize(
    "inspected",
    [
        Completed(exit_status=125, stdout="", stderr="template: no such field IPAM\n"),
        Completed(exit_status=0, stdout="not json\n", stderr=""),
        Completed(exit_status=0, stdout="null\n", stderr=""),
    ],
)
async def test_an_egress_network_vante_cant_check_for_a_gateway_refuses_the_run(
    project: Path, tmp_path: Path, host: Callable[[str], None], inspected: Completed
) -> None:
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, results={"network inspect": inspected})

    message = await failed(project, containers, RunnerError)

    assert message.startswith("vante couldn't check the egress network for a gateway")
    assert containers.runs == []
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log[-2:] == teardown(token)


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
    monkeypatch.setattr(container_runner, "_SETUP_DEADLINE", 0.05)
    write_config(tmp_path, TOR)
    containers = FakeContainerCli(stdout=FOUND_WWW, hanging={stuck})

    message = await failed(project, containers, RunnerError)

    assert message == "setting up the egress network took longer than 0.05 s; the run is refused"
    assert containers.runs == []
    token = containers.log[-1][-1].removeprefix("vante-egress-")
    assert containers.log[-2:] == teardown(token)


def test_a_runs_lease_outlasts_its_setup_kill_and_cleanup_deadlines() -> None:
    bounded = (
        container_runner._SETUP_DEADLINE
        + container_runner._KILL_DEADLINE
        + container_runner._CLEANUP_DEADLINE
    )
    assert bounded < container_runner._LEASE_MARGIN


CORP = (
    '[egress]\nprofile = "corp"\n'
    '[egress.profiles.corp]\nurl = "http://analyst:s%40cret@proxy.corp.example:3128"\n'
)
LEAKY_STDERR = b"[DBG] using proxy http://analyst:s%40cret@10.89.0.7:1080\n[DBG] password s@cret\n"


async def test_a_proxied_runs_stderr_artifact_hides_the_proxys_credentials(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, CORP)
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=LEAKY_STDERR, forwarder_ip="10.89.0.7")

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    evidence = await evidence_of(project, result.summary.evidence)
    [ref] = evidence.artifacts
    async with await Store.open(project) as store:
        stored = store.artifact_path(ref.sha256).read_bytes()
    assert b"s%40cret" not in stored
    assert b"s@cret" not in stored
    assert b"[DBG] using proxy http://***@10.89.0.7:1080\n" in stored


async def test_a_failed_proxied_runs_stderr_tail_hides_the_proxys_credentials(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(tmp_path, CORP)
    containers = FakeContainerCli(
        stdout=FOUND_WWW, stderr=LEAKY_STDERR, exit_status=1, forwarder_ip="10.89.0.7"
    )

    message = await failed(project, containers)

    assert "s%40cret" not in message
    assert "s@cret" not in message
    assert message.endswith("  [DBG] using proxy http://***@10.89.0.7:1080\n  [DBG] password ***")


async def test_a_direct_runs_stderr_artifact_is_kept_byte_for_byte(project: Path) -> None:
    stderr = b"GET https://api.example/v1?key=abc&q=example.com\n\xff\xfe not utf-8\n"
    containers = FakeContainerCli(stdout=FOUND_WWW, stderr=stderr)

    result = await run_adapter(
        project, "subfinder", E1, "acme", registry=registry(), containers=containers
    )

    evidence = await evidence_of(project, result.summary.evidence)
    assert evidence.artifacts == (ArtifactRef(hashlib.sha256(stderr).hexdigest(), "text/x-stderr"),)


async def test_an_https_proxy_profile_is_refused_for_a_container_adapter_before_any_setup(
    project: Path, tmp_path: Path, host: Callable[[str], None]
) -> None:
    write_config(
        tmp_path,
        '[egress]\nprofile = "corp"\n'
        '[egress.profiles.corp]\nurl = "https://analyst:s%40cret@proxy.corp.example:3128"\n',
    )
    containers = FakeContainerCli(stdout=FOUND_WWW)

    message = await failed(project, containers, RunnerError)

    assert message == (
        "the egress profile corp uses an https:// proxy, which container adapters can't use "
        "yet: the egress forwarder relays TCP, so a tool checking the proxy's certificate "
        "would see the forwarder's address instead. Pin subfinder to an http:// or socks5h:// "
        "profile in [egress.adapters]"
    )
    assert "s%40cret" not in message
    assert containers.log == []


async def test_leftovers_are_only_removed_once_both_containers_and_networks_are_listed() -> None:
    # Removing containers and then failing to list networks would hide what was removed.
    broken = Completed(exit_status=1, stdout="", stderr="permission denied\n")
    containers = FakeContainerCli(leftovers="vante-old\t1\n", results={"network ls": broken})

    with pytest.raises(RunnerError, match="couldn't list the leftover networks"):
        await remove_stale(containers)

    assert not [c for c in containers.calls if c.args[0] == "rm"]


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


def test_a_daemon_answer_that_is_down_carries_nothing_else() -> None:
    with pytest.raises(ValueError, match="doesn't answer"):
        DaemonAnswer(down="Cannot connect", podman=True)
    with pytest.raises(ValueError, match="doesn't answer"):
        DaemonAnswer(down="Cannot connect", info={"ServerVersion": "28.0.0"})


async def test_stdin_carries_the_maigret_settings_from_the_config(
    project: Path, tmp_path: Path
) -> None:
    adapters = tmp_path / "adapters"
    (adapters / "maigret").mkdir(parents=True)
    shutil.copy(ROOT / "adapters" / "maigret" / "manifest.toml", adapters / "maigret")
    lock = tmp_path / "images.lock"
    lock.write_text(
        f'[images]\nmaigret = "ghcr.io/jslaw42/vante-adapter-maigret:0.6.7-0123456789ab@{DIGEST}"\n'
    )
    await new_investigation(project, "people", ["username:blue"])
    async with await Store.open(project) as store:
        [blue] = [e.id for e in (await store.snapshot()).entities if e.value == "blue"]
    with (project / "vante.toml").open("a", encoding="utf-8") as config:
        config.write("\n[maigret]\ntop_sites = 50\n")
    header = HeaderRecord(
        contract_version="1.2", adapter=AdapterInfo(name="maigret", version="0.6.7")
    )
    containers = FakeContainerCli(stdout=jsonl(header))

    await run_adapter(
        project,
        "maigret",
        blue,
        "people",
        registry=load_registry(adapters_dir=adapters, lock=lock),
        containers=containers,
    )

    run, _ = only_run(containers)
    # The manifest timeout is 900 s; less the 60 s shutdown margin gives 840 s.
    assert json.loads(run.stdin)["settings"] == {"timeout_seconds": 840, "top_sites": 50}


async def test_stdin_carries_the_fetch_page_user_agent_from_the_config(
    project: Path, tmp_path: Path
) -> None:
    adapters = tmp_path / "adapters"
    (adapters / "fetch-page").mkdir(parents=True)
    shutil.copy(ROOT / "adapters" / "fetch-page" / "manifest.toml", adapters / "fetch-page")
    lock = tmp_path / "images.lock"
    lock.write_text(
        "[images]\n"
        f'"fetch-page" = "ghcr.io/jslaw42/vante-adapter-fetch-page:2.4.0-0123456789ab@{DIGEST}"\n'
    )
    await new_investigation(project, "web", ["url:https://news.example/story"])
    async with await Store.open(project) as store:
        [story] = [e.id for e in (await store.snapshot()).entities if e.type is EntityType.URL]
    with (project / "vante.toml").open("a", encoding="utf-8") as config:
        config.write('\n[fetch_page]\nuser_agent = "vante-test/1.0"\n')
    header = HeaderRecord(
        contract_version="1.2", adapter=AdapterInfo(name="fetch-page", version="2.4.0")
    )
    containers = FakeContainerCli(stdout=jsonl(header))

    await run_adapter(
        project,
        "fetch-page",
        story,
        "web",
        registry=load_registry(adapters_dir=adapters, lock=lock),
        containers=containers,
    )

    run, _ = only_run(containers)
    sent = json.loads(run.stdin)
    # The manifest timeout is 600 s; less the 60 s shutdown margin gives 540 s.
    assert sent["settings"] == {"timeout_seconds": 540, "user_agent": "vante-test/1.0"}
    # news.example isn't a subject host, so the run is passive and gets the project's hosts.
    assert sent["subject_hosts"] == ["example.com"]


async def test_neither_kind_of_adapter_can_write_the_others_snapshot_attributes(
    project: Path,
) -> None:
    class Scanner:
        """A native adapter that owns `ports` and returns whatever attributes it is given."""

        def __init__(self, attributes: dict[str, JsonValue]) -> None:
            self.attributes = attributes

        manifest = AdapterManifest(
            name="scanner",
            version="1.0",
            accepts=frozenset({EntityType.DOMAIN}),
            produces=frozenset({EntityType.DOMAIN}),
            scope=AdapterScope.PASSIVE,
            batch=False,
            timeout=timedelta(seconds=5),
            proxy=True,
            required_keys=frozenset(),
            snapshot_attributes=frozenset({"ports"}),
        )

        async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
            yield self.manifest.header()
            yield EntityRecord(
                ref="www",
                type=EntityType.DOMAIN,
                value="www.example.com",
                attributes=self.attributes,
            )

    def with_scanner(attributes: dict[str, JsonValue]) -> Registry:
        known = registry()
        subfinder = known.get("subfinder")
        assert isinstance(subfinder, ContainerAdapter)
        owner = subfinder.manifest_file.model_copy(update={"snapshot_attributes": ["sources"]})
        native = NativeAdapter(
            adapter=Scanner(attributes), settings=lambda _: None, endpoint=lambda _: None
        )
        return Registry(
            {
                "scanner": native,
                "subfinder": replace(subfinder, manifest_file=owner),
            },
            known.images,
        )

    async def scan(attributes: dict[str, JsonValue]) -> None:
        await run_adapter(
            project,
            "scanner",
            E1,
            "acme",
            registry=with_scanner(attributes),
            transport=httpx2.MockTransport(lambda _: httpx2.Response(404)),
        )

    await scan({"ports": [22]})
    await scan({"ports": [443]})
    before = await snapshot(project)
    assert before.entities[-1].attributes == {"ports": [443]}

    with pytest.raises(IngestError, match="'sources' is a snapshot attribute of the subfinder"):
        await scan({"sources": ["crtsh"]})
    taken = WWW.model_copy(update={"attributes": {"ports": [80]}})
    with pytest.raises(IngestError, match="'ports' is a snapshot attribute of the scanner"):
        await run_adapter(
            project,
            "subfinder",
            E1,
            "acme",
            registry=with_scanner({}),
            containers=FakeContainerCli(stdout=jsonl(HEADER, taken)),
        )
    assert await snapshot(project) == before
