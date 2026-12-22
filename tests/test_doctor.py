"""`vante.doctor.diagnose`: what can run here, and why not (design §5, ADR-0020, ADR-0021).

The container CLI is a fake that never runs Docker, and proxies are fake networks, so
nothing touches the network.
"""

import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx2
import pytest
from conftest import MemoryKeyring
from fake_containers import DAEMON_DOWN, DOCKER_INFO, FakeContainerCli
from fake_proxy import FakeProxy
from fake_registry import adapters_with_holehe_keys
from keyring.backend import KeyringBackend

from vante import container_runner
from vante.adapters.registry import Registry, load_registry
from vante.config import Config, load_config
from vante.container_runner import Completed
from vante.doctor import Check, Report, Status, diagnose
from vante.schema import EntityType
from vante.specialists import Specialist, bundled_specialists

pytestmark = pytest.mark.usefixtures("registry_specialists")

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
MAIGRET = "ghcr.io/jslaw42/vante-adapter-maigret@sha256:" + "ef" * 32
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "1" * 64
ACCOUNT = "providers.gateway.api_key@https://gateway.example/v1"


@pytest.fixture(autouse=True)
def provider_key(fake_keyring: MemoryKeyring) -> None:
    """A key in the keychain, so only the tests about the LLM provider find none."""
    fake_keyring.set_password("vante", ACCOUNT, "sk-gw-doctor-test-key")
    fake_keyring.set_password("vante", "keys.companies_house", "doctor-api-key")


@pytest.fixture
def registry() -> Registry:
    return load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )


@pytest.fixture
def pinned(registry: Registry) -> Registry:
    """The fixture registry without holehe, which images.lock doesn't pin, so it can't run."""
    adapters = {name: a for name, a in registry.adapters.items() if name != "holehe"}
    return Registry(adapters, registry.images)


def pinned_holehe(tmp_path: Path, *, required_keys: str) -> Registry:
    """A registry with holehe (unproxyable), subfinder and the forwarder pinned."""
    adapters = adapters_with_holehe_keys(tmp_path, required_keys)
    repository = "ghcr.io/jslaw42/vante-adapter"
    lock = tmp_path / "images.lock"
    lock.write_text(
        "[images]\n"
        f'subfinder = "{repository}-subfinder:2.6.7-0123456789ab@sha256:{"ab" * 32}"\n'
        f'holehe = "{repository}-holehe:2.0.0-0123456789ab@sha256:{"cd" * 32}"\n'
        f'egress-forwarder = "{repository}-egress-forwarder:1.0.0-aaaaaaaaaaaa@sha256:{"1" * 64}"\n'
    )
    return load_registry(adapters_dir=adapters, lock=lock)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


def statuses(checks: Sequence[Check]) -> dict[str, Status]:
    return {check.name: check.status for check in checks}


async def test_with_a_working_docker_every_pinned_adapter_can_run_direct(
    registry: Registry, project: Path
) -> None:
    report = await diagnose(registry, FakeContainerCli(), Config(), project=project, env={})

    assert isinstance(report, Report)
    assert statuses(report.adapters) == {
        "companies-house": Status.OK,
        "crtsh": Status.OK,
        "rdap": Status.OK,
        "shodan": Status.OK,
        "dns": Status.OK,
        "email-domain": Status.OK,
        "web-search": Status.WARNING,
        "gleif": Status.OK,
        "gravatar": Status.OK,
        "recherche-entreprises": Status.OK,
        "xposedornot": Status.OK,
        "holehe": Status.FAILED,  # images.lock pins no image for it
        "maigret": Status.OK,
        "subfinder": Status.OK,
    }
    assert [check.detail for check in report.adapters if check.name == "subfinder"] == ["can run"]


def check(checks: Sequence[Check], name: str) -> Check:
    [found] = [c for c in checks if c.name == name]
    return found


async def test_a_native_adapter_without_its_key_cant_run_and_says_where_to_put_it(
    registry: Registry, project: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.delete_password("vante", "keys.companies_house")

    report = await diagnose(registry, FakeContainerCli(), Config(), project=project, env={})

    companies_house = check(report.adapters, "companies-house")
    assert companies_house.status is Status.FAILED
    assert "VANTE_KEYS__COMPANIES_HOUSE" in companies_house.detail
    assert check(report.adapters, "dns").status is Status.OK


async def test_a_missing_image_is_reported_and_its_adapter_cant_run_until_it_is_pulled(
    registry: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={SUBFINDER})

    report = await diagnose(registry, containers, Config(), project=project, env={})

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
    registry: Registry, project: Path
) -> None:
    tag = "ghcr.io/jslaw42/vante-adapter-subfinder:2.6.7-0123456789ab"
    containers = FakeContainerCli(missing_images={SUBFINDER}, tagged={tag})

    report = await diagnose(registry, containers, Config(), project=project, env={})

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
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    forwarder = check(report.images, "egress-forwarder")
    assert forwarder.status is Status.WARNING
    assert forwarder.detail == (
        "missing; only proxied container runs need it; run `vante tools pull egress-forwarder`"
    )
    assert report.ok


async def test_without_the_container_cli_only_native_adapters_can_run(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(not_installed=True)

    report = await diagnose(pinned, containers, Config(), project=project, env={})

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
    pinned: Registry, project: Path
) -> None:
    down = Completed(
        exit_status=1,
        stdout='{"ServerVersion": ""}\n',
        stderr="failed to connect to the docker API at unix:///var/run/docker.sock; check if "
        "the path is correct and if the daemon is running\n",
    )
    containers = FakeContainerCli(results={"info": down})

    report = await diagnose(pinned, containers, Config(), project=project, env={})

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
    info: dict[str, object], reason: str, pinned: Registry, project: Path
) -> None:
    # Docker CLIs before 28.1 report a dead daemon inside `info`'s JSON and exit 0.
    containers = FakeContainerCli(info=info)

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    docker = check(report.runtime, "docker")
    assert docker.status is Status.FAILED
    assert docker.detail == f"found, but its daemon doesn't answer: {reason}"
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert not report.ok


async def test_a_daemon_that_doesnt_answer_in_time_fails_the_runtime_check(
    monkeypatch: pytest.MonkeyPatch, pinned: Registry, project: Path
) -> None:
    monkeypatch.setattr(container_runner, "DAEMON_DEADLINE", 0.05)
    containers = FakeContainerCli(hanging={"info"})

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    docker = check(report.runtime, "docker")
    assert docker.status is Status.FAILED
    assert docker.detail == (
        "found, but its daemon doesn't answer: `docker info` took longer than 0.05 s"
    )


async def test_a_docker_info_that_isnt_json_is_a_daemon_that_doesnt_answer(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(
        results={"info": Completed(exit_status=0, stdout="not json", stderr="")}
    )

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    docker = check(report.runtime, "docker")
    assert docker.status is Status.FAILED
    assert (
        docker.detail
        == "found, but its daemon doesn't answer: `docker info` printed no JSON object"
    )


async def test_a_remote_docker_context_is_unsupported_and_shown_without_credentials(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(context_host="tcp://analyst:hunter22@build.example:2376")

    report = await diagnose(pinned, containers, Config(), project=project, env={})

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
    pinned: Registry, project: Path
) -> None:
    report = await diagnose(pinned, FakeContainerCli(), Config(), project=project, env={})

    assert check(report.runtime, "docker").detail == (
        "found; the daemon answers (OrbStack, version 29.8.2)"
    )
    assert check(report.runtime, "context").detail == "local (unix:///var/run/docker.sock)"
    assert check(report.runtime, "rootless").detail == "no"
    assert report.ok


async def test_rootless_docker_is_unsupported(pinned: Registry, project: Path) -> None:
    rootless = ["name=seccomp,profile=builtin", "name=rootless"]
    containers = FakeContainerCli(info={**DOCKER_INFO, "SecurityOptions": rootless})

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    rootless = check(report.runtime, "rootless")
    assert rootless.status is Status.FAILED
    assert rootless.detail == "yes: vante doesn't support rootless Docker yet"
    assert check(report.adapters, "subfinder").status is Status.FAILED


PODMAN_INFO = {
    "host": {"os": "linux", "security": {"rootless": True}},
    "version": {"Version": "5.6.1"},
}


async def test_podman_is_named_and_its_adapters_run_direct(pinned: Registry, project: Path) -> None:
    containers = FakeContainerCli(info=PODMAN_INFO)
    config = Config.model_validate({"container": {"cli": "/usr/bin/podman"}})

    report = await diagnose(pinned, containers, config, project=project, env={})

    assert statuses(report.runtime) == {"podman": Status.WARNING}
    assert check(report.runtime, "podman").detail == (
        "Podman 5.6.1, whose daemon answers; vante supports it for direct runs, but not yet "
        "for proxied container runs"
    )
    assert check(report.adapters, "subfinder").status is Status.OK
    assert not any(call.args[0] == "context" for call in containers.calls)


def mount_check(containers: FakeContainerCli) -> tuple[str, ...]:
    [run] = [c.args for c in containers.calls if c.args[0] == "run" and "--mount" in c.args]
    return run


async def test_the_project_is_mounted_into_a_hardened_container_without_network(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli()

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    mounted = check(report.project, str(project))
    assert mounted.status is Status.OK
    assert mounted.detail == "the container runtime can mount it"
    args = mount_check(containers)
    uid, gid = os.getuid(), os.getgid()
    for flags in (
        ("--rm", "--pull", "never"),
        ("--read-only",),
        ("--cap-drop", "ALL"),
        ("--security-opt", "no-new-privileges"),
        ("--user", f"{uid}:{gid}"),
        ("--network", "none"),
        ("--entrypoint", "python3", FORWARDER),
    ):
        assert any(args[i : i + len(flags)] == flags for i in range(len(args))), flags
    assert str(project.resolve() / "artifacts" / ".runs") in args[args.index("--mount") + 1]
    assert list((project / "artifacts" / ".runs").iterdir()) == []


async def test_a_project_the_runtime_cant_mount_stops_container_adapters_with_a_hint(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(unmountable=True)

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    mounted = check(report.project, str(project))
    assert mounted.status is Status.FAILED
    assert "move the project there, or share its path with the VM" in mounted.detail
    assert check(report.adapters, "subfinder").detail == (
        "can't run: the project mount check failed (see Project)"
    )
    assert check(report.adapters, "dns").status is Status.OK


async def test_a_project_vante_cant_write_run_directories_in_fails_the_mount_check_only(
    pinned: Registry, project: Path
) -> None:
    (project / "artifacts").write_text("not a directory")

    report = await diagnose(pinned, FakeContainerCli(), Config(), project=project, env={})

    mounted = check(report.project, str(project))
    assert mounted.status is Status.FAILED
    assert mounted.detail.startswith("vante couldn't create a run directory in the project: ")
    # The rest of the report is still there.
    assert check(report.adapters, "dns").status is Status.OK
    assert check(report.adapters, "subfinder").status is Status.FAILED


async def test_outside_a_project_the_mount_check_is_skipped(pinned: Registry) -> None:
    containers = FakeContainerCli()

    report = await diagnose(pinned, containers, Config(), project=None, env={})

    assert [(c.name, c.status, c.detail) for c in report.project] == [
        ("mount", Status.SKIPPED, "not checked: not in a project")
    ]
    assert check(report.adapters, "subfinder").status is Status.OK


async def test_without_a_pinned_image_present_the_mount_check_is_skipped(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER, MAIGRET, SUBFINDER})

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    assert check(report.project, str(project)).detail == (
        "not checked: no pinned image is present to check it with"
    )
    assert not any(c.args[0] == "run" for c in containers.calls)


async def test_leftovers_whose_lease_is_past_are_removed_and_others_left_alone(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(
        leftovers="vante-old\t1000\nvante-unleased\t\nvante-live\t9999999999\n",
        leftover_networks="vante-egress-old\t1000\nvante-egress-unleased\tsoon\n",
    )

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    assert [(c.name, c.status, c.detail) for c in report.leftovers] == [
        ("container vante-old", Status.OK, "removed: its lease ran out"),
        (
            "container vante-unleased",
            Status.WARNING,
            "left alone: it has no lease vante can read, so another vante may still be using "
            "it; remove it yourself if none is running",
        ),
        (
            "container vante-live",
            Status.OK,
            "left alone: its lease hasn't run out, so a run may still use it",
        ),
        ("network vante-egress-old", Status.OK, "removed: its lease ran out"),
        (
            "network vante-egress-unleased",
            Status.WARNING,
            "left alone: it has no lease vante can read, so another vante may still be using "
            "it; remove it yourself if none is running",
        ),
    ]
    assert ("rm", "-f", "vante-old") in containers.log
    assert ("network", "rm", "vante-egress-old") in containers.log
    assert containers.log.index(("rm", "-f", "vante-old")) < containers.log.index(
        mount_check(containers)
    )
    assert report.ok


async def test_without_leftovers_there_is_nothing_to_clean_up(
    pinned: Registry, project: Path
) -> None:
    report = await diagnose(pinned, FakeContainerCli(), Config(), project=project, env={})

    assert [(c.name, c.status, c.detail) for c in report.leftovers] == [
        ("leftovers", Status.OK, "none")
    ]


async def test_leftover_run_directories_are_reported_without_removing_them(
    pinned: Registry, project: Path
) -> None:
    runs_dir = project / "artifacts" / ".runs"
    first = runs_dir / "feedface"
    first.mkdir(parents=True)
    raw = first / "raw.txt"
    raw.write_text("unredacted", encoding="utf-8")
    second = runs_dir / "deadbeef"
    second.mkdir()

    report = await diagnose(pinned, FakeContainerCli(), Config(), project=project, env={})

    expected_detail = (
        "left alone under artifacts/.runs: a live run may still use it, or a killed run left "
        "it behind; the next writing command removes it"
    )
    assert [(c.name, c.status, c.detail) for c in report.leftovers] == [
        ("run directory deadbeef", Status.WARNING, expected_detail),
        ("run directory feedface", Status.WARNING, expected_detail),
    ]
    assert report.ok
    # Doctor is read-only for run directories, even after running the mount check.
    assert raw.read_text(encoding="utf-8") == "unredacted"
    assert second.is_dir()


async def test_leftover_run_directories_are_reported_even_without_a_container_runtime(
    pinned: Registry, project: Path
) -> None:
    leftover = project / "artifacts" / ".runs" / "deadbeef"
    leftover.mkdir(parents=True)

    report = await diagnose(
        pinned, FakeContainerCli(not_installed=True), Config(), project=project, env={}
    )

    assert [(c.name, c.status) for c in report.leftovers] == [
        ("run directory deadbeef", Status.WARNING)
    ]
    assert leftover.is_dir()


async def test_unreadable_runs_directory_is_reported_as_a_warning_without_crashing(
    pinned: Registry, project: Path
) -> None:
    if os.getuid() == 0:  # pragma: no cover - root bypasses 0o000 permissions
        pytest.skip("root can read 0o000 directories")
    runs_dir = project / "artifacts" / ".runs"
    runs_dir.mkdir(parents=True)
    runs_dir.chmod(0o000)
    try:
        report = await diagnose(
            pinned, FakeContainerCli(not_installed=True), Config(), project=project, env={}
        )
    finally:
        runs_dir.chmod(0o700)

    [warning] = report.leftovers
    assert warning.name == "run directories"
    assert warning.status is Status.WARNING
    assert warning.detail.startswith("not checked: ")


async def test_direct_is_reported_with_no_proxy(pinned: Registry, project: Path) -> None:
    report = await diagnose(pinned, FakeContainerCli(), Config(), project=project, env={})

    assert [(c.name, c.status, c.detail) for c in report.egress] == [
        ("direct", Status.OK, "selected; no proxy")
    ]


async def test_a_proxy_variable_in_the_environment_stops_every_direct_run(
    pinned: Registry, project: Path
) -> None:
    env = {"HTTPS_PROXY": "http://corp-proxy:3128"}

    report = await diagnose(pinned, FakeContainerCli(), Config(), project=project, env=env)

    direct = check(report.egress, "direct")
    assert direct.status is Status.FAILED
    assert direct.detail.startswith("selected; HTTPS_PROXY is set, but the egress is direct")
    for adapter in ("dns", "subfinder"):
        assert check(report.adapters, adapter).detail == (
            "can't run: its egress profile direct can't be used (see Egress profiles)"
        )
    assert not report.ok


LOCAL_PROXY = "http://analyst:s3cret-pass@127.0.0.1:3128"


def proxied(*, profile: str = "local", url: str = LOCAL_PROXY, cli: str = "docker") -> Config:
    """A config defining the proxy profile `local` and selecting `profile`."""
    return Config.model_validate(
        {
            "container": {"cli": cli},
            "egress": {"profile": profile, "profiles": {"local": {"url": url}}},
        }
    )


def proxy(*, reachable: bool = True) -> FakeProxy:
    return FakeProxy(
        handler=lambda request: httpx2.Response(200), protocol="http", reachable=reachable
    )


async def test_a_proxy_profile_is_checked_from_the_host_and_through_the_egress_forwarder(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli()
    network = proxy()

    report = await diagnose(pinned, containers, proxied(), project=project, network=network, env={})

    assert [(c.name, c.status, c.detail) for c in report.egress] == [
        ("direct", Status.OK, "no proxy"),
        (
            "local",
            Status.OK,
            "selected; http://***@127.0.0.1:3128 is reachable from the host and from a "
            "container through the egress forwarder",
        ),
    ]
    assert network.tcp_connects == [("127.0.0.1", 3128)]
    [create] = [c for c in containers.log if c[:2] == ("network", "create")]
    assert create[2:7] == (
        "--internal",
        "-o",
        "com.docker.network.bridge.gateway_mode_ipv4=isolated",
        "-o",
        "com.docker.network.bridge.gateway_mode_ipv6=isolated",
    )
    egress_network = create[-1]
    token = egress_network.removeprefix("vante-egress-")
    forwarder = f"vante-forwarder-{token}"
    assert containers.log[-4:] == [
        (
            "inspect",
            "--format",
            f'{{{{(index .NetworkSettings.Networks "{egress_network}").IPAddress}}}}',
            forwarder,
        ),
        ("exec", forwarder, "python3", "-I", "-B", "/opt/vante/forwarder.py", "--probe"),
        ("rm", "-f", forwarder, f"vante-{token}"),
        ("network", "rm", egress_network),
    ]
    assert statuses(report.adapters) == {
        "companies-house": Status.OK,
        "crtsh": Status.OK,
        "rdap": Status.OK,
        "shodan": Status.OK,
        "dns": Status.OK,
        "email-domain": Status.OK,
        "web-search": Status.WARNING,
        "gleif": Status.OK,
        "gravatar": Status.OK,
        "recherche-entreprises": Status.OK,
        "xposedornot": Status.OK,
        "maigret": Status.OK,
        "subfinder": Status.OK,
    }
    assert report.ok


async def test_a_proxy_the_host_cant_reach_stops_its_adapters_and_starts_no_forwarder(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli()

    report = await diagnose(
        pinned, containers, proxied(), project=project, network=proxy(reachable=False), env={}
    )

    local = check(report.egress, "local")
    assert local.status is Status.FAILED
    assert local.detail == (
        "selected; the egress profile local can't reach its proxy http://***@127.0.0.1:3128 "
        "([Errno 61] Connection refused); the run is refused rather than sent direct"
    )
    for adapter in ("dns", "subfinder"):
        assert check(report.adapters, adapter).detail == (
            "can't run: its egress profile local can't be used (see Egress profiles)"
        )
    assert not any(c[:2] == ("network", "create") for c in containers.log)
    assert not report.ok


@pytest.mark.parametrize("selected", ["direct", "local"])
async def test_an_adapter_without_network_can_run_whatever_the_egress(
    pinned: Registry, project: Path, selected: str
) -> None:
    # Under direct, the proxy variable stops every run that sends traffic; under local, the
    # unreachable proxy does. Neither concerns email-domain.
    env = {"HTTPS_PROXY": "http://corp-proxy:3128"}

    report = await diagnose(
        pinned,
        FakeContainerCli(),
        proxied(profile=selected),
        project=project,
        network=proxy(reachable=False),
        env=env,
    )

    assert check(report.adapters, "email-domain") == Check(
        name="email-domain", status=Status.OK, detail="can run without network"
    )
    assert check(report.adapters, "dns").status is Status.FAILED


async def test_a_proxy_the_forwarder_cant_reach_on_native_linux_gets_the_loopback_advice(
    pinned: Registry, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    probe = Completed(exit_status=1, stdout="", stderr="host.docker.internal:3128: refused\n")
    containers = FakeContainerCli(daemon="Ubuntu 24.04.1 LTS\tci-runner", results={"exec": probe})

    report = await diagnose(pinned, containers, proxied(), project=project, network=proxy(), env={})

    local = check(report.egress, "local")
    assert local.status is Status.FAILED
    assert local.detail.startswith(
        "selected; http://***@127.0.0.1:3128 is reachable from the host, but not from a "
        "container: the egress profile local can't reach its proxy"
    )
    assert "SocksPort 172.17.0.1:9050" in local.detail
    assert "s3cret-pass" not in local.detail
    assert check(report.adapters, "subfinder").detail == (
        "can't run: its egress profile local can't be used from a container (see Egress profiles)"
    )
    assert check(report.adapters, "dns").status is Status.OK
    assert (
        "network",
        "rm",
        next(c[-1] for c in containers.log if c[:2] == ("network", "create")),
    ) in containers.log


async def test_a_profile_nothing_selects_only_warns_when_it_doesnt_work(
    pinned: Registry, project: Path
) -> None:
    report = await diagnose(
        pinned,
        FakeContainerCli(),
        proxied(profile="direct"),
        project=project,
        network=proxy(reachable=False),
        env={},
    )

    assert check(report.egress, "direct").detail == "selected; no proxy"
    assert check(report.egress, "local").status is Status.WARNING
    assert report.ok


def pinned_direct(config: Config) -> Config:
    """`config` with all container adapters pinned to direct."""
    data = config.model_dump(mode="json")
    data["egress"]["adapters"] = {"subfinder": "direct", "maigret": "direct"}
    return Config.model_validate(data)


async def test_a_profile_only_native_adapters_use_only_warns_when_containers_cant_use_it(
    pinned: Registry, project: Path
) -> None:
    # dns, a native adapter, can use an https proxy; container adapters are pinned to direct.
    config = pinned_direct(proxied(url="https://proxy.corp.example:8443"))

    report = await diagnose(
        pinned, FakeContainerCli(), config, project=project, network=proxy(), env={}
    )

    assert check(report.egress, "local").status is Status.WARNING
    assert statuses(report.adapters) == {
        "companies-house": Status.OK,
        "crtsh": Status.OK,
        "rdap": Status.OK,
        "shodan": Status.OK,
        "dns": Status.OK,
        "email-domain": Status.OK,
        "web-search": Status.WARNING,
        "gleif": Status.OK,
        "gravatar": Status.OK,
        "recherche-entreprises": Status.OK,
        "xposedornot": Status.OK,
        "maigret": Status.OK,
        "subfinder": Status.OK,
    }
    assert report.ok


async def test_a_missing_forwarder_doesnt_fail_a_profile_no_container_adapter_uses(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})
    config = pinned_direct(proxied())

    report = await diagnose(pinned, containers, config, project=project, network=proxy(), env={})

    assert check(report.images, "egress-forwarder").status is Status.WARNING
    assert check(report.egress, "local").status is Status.WARNING
    assert statuses(report.adapters) == {
        "companies-house": Status.OK,
        "crtsh": Status.OK,
        "rdap": Status.OK,
        "shodan": Status.OK,
        "dns": Status.OK,
        "email-domain": Status.OK,
        "web-search": Status.WARNING,
        "gleif": Status.OK,
        "gravatar": Status.OK,
        "recherche-entreprises": Status.OK,
        "xposedornot": Status.OK,
        "maigret": Status.OK,
        "subfinder": Status.OK,
    }
    assert report.ok


async def test_a_selected_profile_no_adapter_runs_under_only_warns_when_it_doesnt_work(
    pinned: Registry, project: Path
) -> None:
    data = proxied().model_dump(mode="json")
    data["egress"]["adapters"] = {
        "maigret": "direct",
        "subfinder": "direct",
        "dns": "direct",
        "companies-house": "direct",
        "crtsh": "direct",
        "rdap": "direct",
        "shodan": "direct",
    }
    data["egress"]["adapters"] = {adapter.name: "direct" for adapter in pinned if adapter.network}

    report = await diagnose(
        pinned,
        FakeContainerCli(),
        Config.model_validate(data),
        project=project,
        network=proxy(reachable=False),
        env={},
    )

    assert check(report.egress, "local").status is Status.WARNING
    assert report.ok


async def test_a_short_proxy_password_doesnt_garble_vantes_own_messages(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})
    config = proxied(url="http://u:p@127.0.0.1:3128")

    report = await diagnose(pinned, containers, config, project=project, network=proxy(), env={})

    assert check(report.egress, "local").detail == (
        "selected; http://***@127.0.0.1:3128 is reachable from the host, but not from a "
        "container: the egress forwarder image isn't present locally; "
        "run `vante tools pull egress-forwarder`"
    )


async def test_an_adapter_that_cant_use_a_proxy_gets_the_direct_pin_hint(
    project: Path, tmp_path: Path
) -> None:
    registry = pinned_holehe(tmp_path, required_keys="[]")

    report = await diagnose(
        registry, FakeContainerCli(), proxied(), project=project, network=proxy(), env={}
    )

    assert check(report.adapters, "holehe").detail == (
        "can't run: the holehe adapter can't run behind a proxy, but the egress profile local "
        "is selected for it; pin it to direct in the project config ([egress.adapters] holehe = "
        '"direct") to run it'
    )


async def test_under_podman_a_proxy_profile_stops_container_adapters_but_not_native_ones(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(info=PODMAN_INFO)
    config = proxied(cli="podman")

    report = await diagnose(pinned, containers, config, project=project, network=proxy(), env={})

    assert check(report.egress, "local").detail == (
        "selected; http://***@127.0.0.1:3128 is reachable from the host, but not from a "
        "container: vante doesn't support proxied container runs on Podman yet"
    )
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert check(report.adapters, "dns").status is Status.OK
    assert not any(c[:2] == ("network", "create") for c in containers.log)


async def test_an_https_proxy_profile_stops_container_adapters(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli()
    config = proxied(url="https://proxy.corp.example:8443")

    report = await diagnose(pinned, containers, config, project=project, network=proxy(), env={})

    assert "which container adapters can't use yet" in check(report.egress, "local").detail
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert check(report.adapters, "dns").status is Status.OK
    assert not any(c[:2] == ("network", "create") for c in containers.log)


async def test_a_missing_egress_forwarder_stops_container_adapters_under_a_proxy_profile(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})

    report = await diagnose(pinned, containers, proxied(), project=project, network=proxy(), env={})

    forwarder = check(report.images, "egress-forwarder")
    assert (forwarder.status, forwarder.detail) == (
        Status.FAILED,
        "missing; run `vante tools pull egress-forwarder`",
    )
    assert check(report.egress, "local").detail.endswith(
        "but not from a container: the egress forwarder image isn't present locally; "
        "run `vante tools pull egress-forwarder`"
    )
    assert check(report.adapters, "subfinder").status is Status.FAILED


@pytest.fixture
def needs_a_key(tmp_path: Path) -> Registry:
    """A registry whose one container adapter, holehe, is pinned and needs the hibp key."""
    return pinned_holehe(tmp_path, required_keys='["hibp"]')


async def test_an_adapter_whose_required_key_isnt_set_anywhere_cant_run(
    needs_a_key: Registry, project: Path
) -> None:
    report = await diagnose(needs_a_key, FakeContainerCli(), Config(), project=project, env={})

    assert check(report.adapters, "holehe").detail == (
        "can't run: it needs the hibp key; set [keys] hibp in the global config or "
        "VANTE_KEYS__HIBP, or store it in the OS keychain (service vante, account keys.hibp)"
    )


async def test_a_required_key_in_the_os_keychain_lets_the_adapter_run(
    needs_a_key: Registry, project: Path, fake_keyring: KeyringBackend
) -> None:
    fake_keyring.set_password("vante", "keys.hibp", "hibp-key-from-keychain")

    report = await diagnose(needs_a_key, FakeContainerCli(), Config(), project=project, env={})

    assert check(report.adapters, "holehe").detail == "can run"


async def test_a_required_key_in_the_config_lets_the_adapter_run(
    needs_a_key: Registry, project: Path
) -> None:
    config = Config.model_validate({"keys": {"hibp": "hibp-key-from-config"}})

    report = await diagnose(needs_a_key, FakeContainerCli(), config, project=project, env={})

    assert check(report.adapters, "holehe").detail == "can run"


async def test_a_forwarder_digest_mismatch_is_only_a_warning_when_every_adapter_runs_direct(
    pinned: Registry, project: Path
) -> None:
    tag = "ghcr.io/jslaw42/vante-adapter-egress-forwarder:1.0.0-aaaaaaaaaaaa"
    containers = FakeContainerCli(missing_images={FORWARDER}, tagged={tag})

    report = await diagnose(pinned, containers, Config(), project=project, env={})

    forwarder = check(report.images, "egress-forwarder")
    assert forwarder.status is Status.WARNING
    assert forwarder.detail.startswith(f"digest mismatch: {tag} is present, but not as the pinned")
    assert forwarder.detail.endswith(
        "; only proxied container runs need it; run `vante tools pull egress-forwarder`"
    )
    assert report.ok


@pytest.mark.usefixtures("nonroot_uid")
async def test_cancelling_doctor_during_egress_teardown_finishes_rm_and_network_rm(
    pinned: Registry, project: Path
) -> None:
    rm_started = asyncio.Event()
    release_rm = asyncio.Event()
    completed: list[tuple[str, ...]] = []

    async def gate(args: tuple[str, ...]) -> None:
        if args[0] == "rm":
            rm_started.set()
            await release_rm.wait()
        completed.append(args)

    containers = FakeContainerCli(on_call=gate)
    task = asyncio.create_task(
        diagnose(pinned, containers, proxied(), project=project, network=proxy(), env={})
    )
    await asyncio.wait_for(rm_started.wait(), timeout=5)

    task.cancel()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    assert not task.done()

    release_rm.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    [create] = [c for c in containers.log if c[:2] == ("network", "create")]
    egress_network = create[-1]
    token = egress_network.removeprefix("vante-egress-")
    expected = [
        ("rm", "-f", f"vante-forwarder-{token}", f"vante-{token}"),
        ("network", "rm", egress_network),
    ]
    assert containers.log[-2:] == expected
    assert completed[-2:] == expected


@pytest.mark.usefixtures("nonroot_uid")
async def test_cancelling_doctor_during_mount_check_removes_the_container_and_run_dir(
    pinned: Registry, project: Path
) -> None:
    mount_started = asyncio.Event()
    rm_started = asyncio.Event()
    release_rm = asyncio.Event()
    completed: list[tuple[str, ...]] = []

    async def gate(args: tuple[str, ...]) -> None:
        if args[0] == "run" and "--mount" in args:
            mount_started.set()
            await asyncio.Event().wait()
        if args[0] == "rm":
            rm_started.set()
            await release_rm.wait()
        completed.append(args)

    containers = FakeContainerCli(on_call=gate)
    task = asyncio.create_task(diagnose(pinned, containers, Config(), project=project, env={}))
    await asyncio.wait_for(mount_started.wait(), timeout=5)

    # First cancel interrupts the mount check container and starts teardown.
    task.cancel()
    await asyncio.wait_for(rm_started.wait(), timeout=5)

    # Second cancel during teardown must still wait for `rm -f` to complete.
    task.cancel()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
    assert not task.done()

    release_rm.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    args = mount_check(containers)
    name = args[args.index("--name") + 1]
    assert containers.log[-1] == ("rm", "-f", name)
    assert completed[-1] == ("rm", "-f", name)
    assert list((project / "artifacts" / ".runs").iterdir()) == []


async def test_doctor_reports_direct_llm_egress_by_default_even_when_adapters_use_a_proxy(
    pinned: Registry, project: Path
) -> None:
    report = await diagnose(
        pinned, FakeContainerCli(), proxied(), project=project, network=proxy(), env={}
    )

    assert check(report.llm, "egress") == Check(
        name="egress", status=Status.OK, detail="direct: no proxy"
    )
    assert report.ok


async def test_doctor_reports_reachable_llm_proxy_independent_of_container_proxy_support(
    pinned: Registry, project: Path
) -> None:
    config = Config.model_validate(
        {
            "egress": {"profiles": {"corp": {"url": "socks5h://analyst:s3cret@proxy.corp:8443"}}},
            "llm": {"egress": "corp"},
        }
    )
    containers = FakeContainerCli(missing_images={FORWARDER})

    report = await diagnose(pinned, containers, config, project=project, network=proxy(), env={})

    llm_egress = check(report.llm, "egress")
    assert llm_egress.status is Status.OK
    assert llm_egress.detail == "corp: socks5h://***@proxy.corp:8443 is reachable from the host"
    assert "s3cret" not in llm_egress.detail
    assert check(report.egress, "corp").status is Status.WARNING
    assert report.ok


async def test_doctor_fails_when_llm_egress_proxy_is_unreachable(
    pinned: Registry, project: Path
) -> None:
    config = Config.model_validate(
        {
            "egress": {
                "profiles": {"corp": {"url": "socks5h://analyst:s3cret-pass@127.0.0.1:3128"}}
            },
            "llm": {"egress": "corp"},
        }
    )

    report = await diagnose(
        pinned, FakeContainerCli(), config, project=project, network=proxy(reachable=False), env={}
    )

    llm_egress = check(report.llm, "egress")
    assert llm_egress.status is Status.FAILED
    assert llm_egress.detail == (
        "corp: the egress profile corp can't reach its proxy socks5h://***@127.0.0.1:3128 "
        "([Errno 61] Connection refused); the run is refused rather than sent direct"
    )
    assert "s3cret-pass" not in llm_egress.detail
    assert check(report.egress, "corp").status is Status.FAILED
    assert statuses(report.adapters) == {
        "companies-house": Status.OK,
        "crtsh": Status.OK,
        "rdap": Status.OK,
        "shodan": Status.OK,
        "dns": Status.OK,
        "email-domain": Status.OK,
        "web-search": Status.WARNING,
        "gleif": Status.OK,
        "gravatar": Status.OK,
        "recherche-entreprises": Status.OK,
        "xposedornot": Status.OK,
        "maigret": Status.OK,
        "subfinder": Status.OK,
    }
    assert not report.ok


async def test_doctor_fails_direct_llm_egress_when_https_proxy_env_is_set_even_for_proxied_adapters(
    pinned: Registry, project: Path
) -> None:
    env = {"HTTPS_PROXY": "http://corp-proxy:3128"}

    report = await diagnose(
        pinned, FakeContainerCli(), proxied(), project=project, network=proxy(), env=env
    )

    llm_egress = check(report.llm, "egress")
    assert llm_egress.status is Status.FAILED
    assert llm_egress.detail.startswith("direct: HTTPS_PROXY is set, but the egress is direct")
    assert check(report.egress, "direct").status is Status.FAILED
    # Adapters use the `local` profile, which ignores HTTPS_PROXY.
    assert statuses(report.adapters) == {
        "companies-house": Status.OK,
        "crtsh": Status.OK,
        "rdap": Status.OK,
        "shodan": Status.OK,
        "dns": Status.OK,
        "email-domain": Status.OK,
        "web-search": Status.WARNING,
        "gleif": Status.OK,
        "gravatar": Status.OK,
        "recherche-entreprises": Status.OK,
        "xposedornot": Status.OK,
        "maigret": Status.OK,
        "subfinder": Status.OK,
    }
    assert not report.ok


@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_doctor_rejects_reachable_non_socks_llm_proxy(
    pinned: Registry, project: Path, scheme: str
) -> None:
    config = Config.model_validate(
        {
            "egress": {"profiles": {"corp": {"url": f"{scheme}://user:s3cret@proxy.corp:8443"}}},
            "llm": {"egress": "corp"},
        }
    )
    report = await diagnose(
        pinned, FakeContainerCli(), config, project=project, network=proxy(), env={}
    )

    result = check(report.llm, "egress")
    assert result.status is Status.FAILED
    assert "corp" in result.detail
    assert "socks5h" in result.detail
    assert "s3cret" not in result.detail
    assert not report.ok


async def test_a_missing_provider_key_is_a_warning_that_points_at_setup(
    pinned: Registry, project: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.delete_password("vante", ACCOUNT)
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(project / "xdg"),
            "VANTE_PROVIDERS__GATEWAY__BASE_URL": "https://gateway.example/v1",
            "VANTE_MODELS__LEAD": "gateway:big-model",
        }
    )

    report = await diagnose(
        pinned, FakeContainerCli(), config, project=project, network=proxy(), env={}
    )

    missing = check(report.llm, "gateway")
    assert missing.status is Status.WARNING
    assert "run `vante setup`" in missing.detail
    assert report.ok


def _specialist(name: str, accepts: set[EntityType], *adapters: str) -> Specialist:
    return Specialist(
        name=name,
        description=f"{name} specialist",
        accepts=frozenset(accepts),
        adapters=adapters,
        prompt=f"Run {', '.join(adapters)} and report.",
    )


async def test_doctor_reports_enabled_specialists_without_extra_docker_calls(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli()
    catalog = {
        "infra-mapper": bundled_specialists(pinned)["infra-mapper"],
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned, containers, Config(), project=project, env={}, specialists=catalog
    )

    assert report.specialists == (
        Check(
            name="infra-mapper",
            status=Status.OK,
            detail="enabled (adapters: dns, subfinder, crtsh, rdap)",
        ),
        Check(name="sub-only", status=Status.OK, detail="enabled (adapters: subfinder)"),
    )
    assert report.ok
    # `info` and each `image inspect` run once in doctor, not a second time for specialists.
    assert sum(1 for call in containers.log if call[0] == "info") == 1
    assert containers.inspected.count(SUBFINDER) == 1


@pytest.mark.parametrize(
    ("containers", "expected_reason", "expected_info_calls"),
    [
        (
            FakeContainerCli(
                results={"info": Completed(exit_status=1, stdout="", stderr=f"{DAEMON_DOWN}\n")},
                missing_images={SUBFINDER},
            ),
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
            1,
        ),
        (
            FakeContainerCli(not_installed=True, missing_images={SUBFINDER}),
            "the container CLI 'docker' isn't installed or isn't on PATH; "
            "install Docker, OrbStack, Colima or Podman, or set container.cli",
            0,
        ),
    ],
    ids=["daemon-not-running", "cli-missing"],
)
async def test_doctor_reports_disabled_container_only_specialist_when_runtime_is_unavailable(
    pinned: Registry,
    project: Path,
    containers: FakeContainerCli,
    expected_reason: str,
    expected_info_calls: int,
) -> None:
    catalog = {
        **bundled_specialists(pinned),
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned, containers, Config(), project=project, env={}, specialists=catalog
    )

    sub_only = check(report.specialists, "sub-only")
    assert sub_only.status is Status.WARNING
    assert sub_only.detail == (
        "disabled, proposes nothing: no runnable or pullable adapters "
        f"(subfinder: {expected_reason})"
    )
    mapper = check(report.specialists, "infra-mapper")
    assert mapper.status is Status.WARNING
    assert (
        mapper.detail
        == f"enabled (adapters: dns, crtsh, rdap; unavailable: subfinder: {expected_reason})"
    )
    assert not report.ok
    assert sum(1 for call in containers.log if call[0] == "info") == expected_info_calls
    assert containers.inspected == []


async def test_doctor_reports_pullable_container_only_specialist_as_enabled_not_disabled(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(missing_images={SUBFINDER})
    catalog = {
        **bundled_specialists(pinned),
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned, containers, Config(), project=project, env={}, specialists=catalog
    )

    assert check(report.specialists, "sub-only") == Check(
        name="sub-only", status=Status.WARNING, detail="enabled (adapters: subfinder (not pulled))"
    )
    assert check(report.specialists, "infra-mapper") == Check(
        name="infra-mapper",
        status=Status.WARNING,
        detail="enabled (adapters: dns, subfinder (not pulled), crtsh, rdap)",
    )


async def test_doctor_reports_specialist_disabled_by_missing_required_key(
    needs_a_key: Registry, project: Path
) -> None:
    catalog = {
        "email-recon": _specialist("email-recon", {EntityType.EMAIL}, "holehe"),
    }

    report = await diagnose(
        needs_a_key, FakeContainerCli(), Config(), project=project, env={}, specialists=catalog
    )

    email = check(report.specialists, "email-recon")
    assert email.status is Status.WARNING
    assert email.detail == (
        "disabled, proposes nothing: no runnable or pullable adapters "
        "(holehe: missing required key: hibp)"
    )


async def test_doctor_marks_config_deselected_specialist_skipped_without_failing_report(
    pinned: Registry, project: Path
) -> None:
    catalog = {
        **bundled_specialists(pinned),
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }
    config = Config(specialists=("infra-mapper",))

    report = await diagnose(
        pinned,
        FakeContainerCli(),
        config,
        project=project,
        env={},
        specialists=catalog,
        source=lambda key: "project config /case/vante.toml" if key == "specialists" else None,
    )

    assert check(report.specialists, "infra-mapper") == Check(
        name="infra-mapper",
        status=Status.OK,
        detail="enabled (adapters: dns, subfinder, crtsh, rdap)",
    )
    assert check(report.specialists, "sub-only") == Check(
        name="sub-only",
        status=Status.SKIPPED,
        detail="disabled: not selected by specialists in project config /case/vante.toml",
    )
    assert report.ok


async def test_doctor_disables_container_only_specialist_under_remote_context_without_contacting_it(
    pinned: Registry, project: Path
) -> None:
    containers = FakeContainerCli(context_host="tcp://analyst:hunter22@build.example:2376")
    catalog = {
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned, containers, Config(), project=project, env={}, specialists=catalog
    )

    sub_only = check(report.specialists, "sub-only")
    assert sub_only.status is Status.WARNING
    assert "remote Docker contexts" in sub_only.detail
    assert "hunter22" not in sub_only.detail
    assert not [c for c in containers.log if c[0] != "context"]


async def test_web_search_warns_that_it_cant_run_without_a_search_instance(
    registry: Registry,
) -> None:
    report = await diagnose(registry, FakeContainerCli(), Config(), project=None, env={})

    search = check(report.adapters, "web-search")
    assert search.status is Status.WARNING
    assert search.detail == (
        "can't run: web-search needs a search instance; "
        "set [search] url in the global config or VANTE_SEARCH__URL"
    )


async def test_web_search_is_ok_with_a_search_instance_and_never_shows_it(
    registry: Registry,
) -> None:
    config = Config.model_validate({"search": {"url": "https://user:secretpass@search.example"}})

    report = await diagnose(registry, FakeContainerCli(), config, project=None, env={})

    assert check(report.adapters, "web-search").status is Status.OK
    assert "secretpass" not in repr(report)
    assert "search.example" not in repr(report)
