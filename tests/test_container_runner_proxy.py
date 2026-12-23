"""Proxied container runs: the egress network and the egress forwarder (ADR-0021)."""

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from adapter_runs import run_adapter
from container_run_support import (
    CLEARED_PROXY_ARGS,
    STALE_CLEANUP,
    TOR,
    evidence_of,
    failed,
    forwarder_run,
    image_checks,
    only_run,
    proxied_setup,
    teardown,
    write_config,
)
from fake_containers import FakeContainerCli
from fake_registry import E1, FOUND_WWW, REGISTRY_FIXTURES
from fake_registry import FORWARDER_IMAGE as FORWARDER
from fake_registry import SUBFINDER_IMAGE as IMAGE
from fake_registry import fixture_registry as registry

from vante.adapters.base import (
    RunnerError,
)
from vante.adapters.registry import load_registry
from vante.container_runner import Completed
from vante.store import ArtifactRef, Store

pytestmark = pytest.mark.usefixtures("clean_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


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
