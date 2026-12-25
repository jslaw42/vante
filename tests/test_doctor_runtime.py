"""What `vante doctor` says about the container runtime and the pinned images.

The container CLI is a fake that never runs Docker, and proxies are fake networks, so
nothing touches the network.
"""

from pathlib import Path

import pytest
from doctor_support import PODMAN_INFO, check, statuses
from fake_containers import DAEMON_DOWN, DOCKER_INFO, FakeContainerCli
from fake_registry import FORWARDER_IMAGE as FORWARDER
from fake_registry import SUBFINDER_IMAGE as SUBFINDER

from vante.adapters.registry import Registry
from vante.config import Config
from vante.container_runner import Completed, _daemon
from vante.doctor import EffectiveConfig, Machine, Status, diagnose

pytestmark = pytest.mark.usefixtures("registry_specialists", "provider_key")


async def test_a_missing_image_is_reported_and_its_adapter_cant_run_until_it_is_pulled(
    registry: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={SUBFINDER})

    report = await diagnose(
        registry,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    image = check(report.images, "subfinder")
    assert image.status is Status.FAILED
    assert image.detail == "missing; run `vante tools pull subfinder`"
    assert check(report.images, "egress-forwarder").status is Status.OK
    subfinder = check(report.adapters, "subfinder")
    assert subfinder.status is Status.FAILED
    assert subfinder.detail == "can't run: its image isn't pulled; run `vante tools pull subfinder`"
    assert containers.pulls == []
    assert not report.ok


async def test_an_image_tagged_like_the_pin_but_with_another_digest_is_a_mismatch(
    registry: Registry, bare_project: Path
) -> None:
    tag = "ghcr.io/jslaw42/vante-adapter-subfinder:2.6.7-0123456789ab"
    containers = FakeContainerCli(missing_images={SUBFINDER}, tagged={tag})

    report = await diagnose(
        registry,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    image = check(report.images, "subfinder")
    assert image.status is Status.FAILED
    assert image.detail == (
        f"digest mismatch: {tag} is present, but not as the pinned sha256:{'ab' * 32}; "
        "run `vante tools pull subfinder`"
    )
    assert check(report.adapters, "subfinder").detail == (
        "can't run: its image isn't pulled; run `vante tools pull subfinder`"
    )


async def test_a_missing_egress_forwarder_is_only_a_warning_when_every_adapter_runs_direct(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    forwarder = check(report.images, "egress-forwarder")
    assert forwarder.status is Status.WARNING
    assert forwarder.detail == (
        "missing; only proxied container runs need it; run `vante tools pull egress-forwarder`"
    )
    assert report.ok


async def test_without_the_container_cli_only_native_adapters_can_run(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(not_installed=True)

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    cli = check(report.runtime, "docker")
    assert cli.status is Status.FAILED
    assert "isn't installed or isn't on PATH" in cli.detail
    assert statuses(report.images) == {
        "egress-forwarder": Status.SKIPPED,
        "maigret": Status.SKIPPED,
        "subfinder": Status.SKIPPED,
    }
    assert check(report.adapters, "dns").status is Status.OK
    assert check(report.adapters, "subfinder").detail == (
        "can't run: the container CLI docker isn't usable"
    )
    assert not report.ok


async def test_a_daemon_that_doesnt_answer_is_named_with_the_clis_error(
    pinned: Registry, bare_project: Path
) -> None:
    down = Completed(
        exit_status=1,
        stdout='{"ServerVersion": ""}\n',
        stderr="failed to connect to the docker API at unix:///var/run/docker.sock; check if "
        "the path is correct and if the daemon is running\n",
    )
    containers = FakeContainerCli(results={"info": down})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert check(report.runtime, "docker").detail == (
        "found, but its daemon doesn't answer: failed to connect to the docker API at "
        "unix:///var/run/docker.sock; check if the path is correct and if the daemon is running"
    )
    assert check(report.adapters, "subfinder").status is Status.FAILED


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        ({"ServerErrors": [DAEMON_DOWN], "ServerVersion": ""}, DAEMON_DOWN),
        ({"ServerVersion": ""}, "`docker info` names no version"),
        ({}, "`docker info` names no version"),
        ({"ServerErrors": [" "]}, "`docker info` reports server errors"),
    ],
    ids=["server-errors", "empty-server-version", "empty-json", "blank-server-error"],
)
async def test_a_docker_info_that_exits_0_without_a_daemon_is_a_daemon_that_doesnt_answer(
    info: dict[str, object], reason: str, pinned: Registry, bare_project: Path
) -> None:
    # Docker CLIs before 28.1 report a dead daemon inside `info`'s JSON and exit 0.
    containers = FakeContainerCli(info=info)

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    docker = check(report.runtime, "docker")
    assert docker.status is Status.FAILED
    assert docker.detail == f"found, but its daemon doesn't answer: {reason}"
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert not report.ok


async def test_a_daemon_that_doesnt_answer_in_time_fails_the_runtime_check(
    monkeypatch: pytest.MonkeyPatch, pinned: Registry, bare_project: Path
) -> None:
    monkeypatch.setattr(_daemon, "DAEMON_DEADLINE", 0.05)
    containers = FakeContainerCli(hanging={"info"})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    docker = check(report.runtime, "docker")
    assert docker.status is Status.FAILED
    assert docker.detail == (
        "found, but its daemon doesn't answer: `docker info` took longer than 0.05 s"
    )


async def test_a_docker_info_that_isnt_json_is_a_daemon_that_doesnt_answer(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(
        results={"info": Completed(exit_status=0, stdout="not json", stderr="")}
    )

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    docker = check(report.runtime, "docker")
    assert docker.status is Status.FAILED
    assert (
        docker.detail
        == "found, but its daemon doesn't answer: `docker info` printed no JSON object"
    )


async def test_a_remote_docker_context_is_unsupported_and_shown_without_credentials(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(context_host="tcp://analyst:hunter22@build.example:2376")

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    context = check(report.runtime, "context")
    assert context.status is Status.FAILED
    assert context.detail == (
        "remote (tcp://***@build.example:2376): vante doesn't support remote Docker contexts yet"
    )
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert check(report.adapters, "dns").status is Status.OK
    # A remote daemon is never contacted, which could send traffic around a proxy profile.
    assert not [c for c in containers.log if c[0] != "context"]


async def test_a_local_docker_context_and_rootful_daemon_are_reported_ok(
    pinned: Registry, bare_project: Path
) -> None:
    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert check(report.runtime, "docker").detail == (
        "found; the daemon answers (OrbStack, version 29.8.2)"
    )
    assert check(report.runtime, "context").detail == "local (unix:///var/run/docker.sock)"
    assert check(report.runtime, "rootless").detail == "no"
    assert report.ok


async def test_rootless_docker_is_unsupported(pinned: Registry, bare_project: Path) -> None:
    rootless = ["name=seccomp,profile=builtin", "name=rootless"]
    containers = FakeContainerCli(info={**DOCKER_INFO, "SecurityOptions": rootless})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    rootless = check(report.runtime, "rootless")
    assert rootless.status is Status.FAILED
    assert rootless.detail == "yes: vante doesn't support rootless Docker yet"
    assert check(report.adapters, "subfinder").status is Status.FAILED


async def test_podman_is_named_and_its_adapters_run_direct(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(info=PODMAN_INFO)
    config = Config.model_validate({"container": {"cli": "/usr/bin/podman"}})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    assert statuses(report.runtime) == {"podman": Status.WARNING}
    assert check(report.runtime, "podman").detail == (
        "Podman 5.6.1, whose daemon answers; vante supports it for direct runs, but not yet "
        "for proxied container runs"
    )
    assert check(report.adapters, "subfinder").status is Status.OK
    assert not any(call.args[0] == "context" for call in containers.calls)


async def test_a_forwarder_digest_mismatch_is_only_a_warning_when_every_adapter_runs_direct(
    pinned: Registry, bare_project: Path
) -> None:
    tag = "ghcr.io/jslaw42/vante-adapter-egress-forwarder:1.0.0-aaaaaaaaaaaa"
    containers = FakeContainerCli(missing_images={FORWARDER}, tagged={tag})

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    forwarder = check(report.images, "egress-forwarder")
    assert forwarder.status is Status.WARNING
    assert forwarder.detail.startswith(f"digest mismatch: {tag} is present, but not as the pinned")
    assert forwarder.detail.endswith(
        "; only proxied container runs need it; run `vante tools pull egress-forwarder`"
    )
    assert report.ok
