"""The container runner: a container adapter run through `run_adapter`, with a fake container CLI.

pytest never runs Docker (ADR-0020): `FakeContainerCli` records the argv and replays a canned
run. The fixture registry pins `subfinder` (version 2.6.7) and has `holehe` unpinned.
"""

import asyncio
import hashlib
import json
import os
import re
import stat
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli, FakeRun, jsonl

from vante import container_runner
from vante.adapters.base import AdapterRunError, RunnerError
from vante.adapters.registry import Registry, load_registry
from vante.ingest import IngestError
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    AdapterInfo,
    ArtifactRecord,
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
        "contract_version": "1.1",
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

    _, token = only_run(containers)
    evidence = await evidence_of(project, result.summary.evidence)
    assert evidence.command == (
        f"docker run --rm -i --pull never --name vante-{token} --label vante.run={token} "
        "--read-only --tmpfs /tmp:rw,nosuid,nodev,size=67108864 --cap-drop ALL "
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
    assert evidence.artifacts == (ArtifactRef(sha256, "text/plain"),)
    async with await Store.open(project) as store:
        assert store.artifact_path(sha256).read_bytes() == stderr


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
        ArtifactRef(hashlib.sha256(b"done\n").hexdigest(), "text/plain"),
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


async def test_a_container_run_under_a_proxy_profile_is_refused_never_run_direct(
    project: Path, tmp_path: Path
) -> None:
    # Proxied container runs come with the egress forwarder; until then, fail closed (ADR-0021).
    write_config(
        tmp_path,
        '[egress]\nprofile = "tor"\n[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n',
    )
    containers = FakeContainerCli(stdout=FOUND_WWW)

    message = await failed(project, containers, RunnerError)

    assert "egress profile tor" in message
    assert containers.runs == []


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
