"""The container runner: a container adapter run through `run_adapter`, with a fake container CLI.

pytest never runs Docker (ADR-0020): `FakeContainerCli` records the argv and replays a canned
run. The fixture registry pins `subfinder` (version 2.6.7) and has `holehe` unpinned.
"""

import json
import os
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx2
import pytest
from adapter_runs import run_adapter
from container_run_support import (
    CLEARED_PROXY_ARGS,
    evidence_of,
    failed,
    hardened_run,
    only_run,
    snapshot,
    write_config,
)
from fake_containers import FakeContainerCli, FakeRun, jsonl
from fake_registry import DIGEST, E1, FOUND_WWW, HEADER, WWW
from fake_registry import SUBFINDER_IMAGE as IMAGE
from fake_registry import fixture_registry as registry
from pydantic import JsonValue

from vante.adapters.base import (
    AdapterManifest,
    AdapterScope,
    RunContext,
    RunnerError,
)
from vante.adapters.registry import ContainerAdapter, NativeAdapter, Registry
from vante.container_runner import DaemonAnswer
from vante.ingest import IngestError
from vante.project import init_project, new_investigation
from vante.schema import (
    ContractRecord,
    EntityRecord,
    EntityType,
)

pytestmark = pytest.mark.usefixtures("clean_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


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


def test_a_daemon_answer_that_is_down_carries_nothing_else() -> None:
    with pytest.raises(ValueError, match="doesn't answer"):
        DaemonAnswer(down="Cannot connect", podman=True)
    with pytest.raises(ValueError, match="doesn't answer"):
        DaemonAnswer(down="Cannot connect", info={"ServerVersion": "28.0.0"})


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
