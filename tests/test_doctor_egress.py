"""What `vante doctor` says about egress profiles, and which adapters they stop.

The container CLI is a fake that never runs Docker, and proxies are fake networks, so
nothing touches the network.
"""

import asyncio
import sys
from pathlib import Path

import pytest
from doctor_support import PODMAN_INFO, check, pinned_holehe, proxied, proxy, statuses
from fake_containers import FakeContainerCli
from fake_registry import FORWARDER_IMAGE as FORWARDER

from vante.adapters.registry import Registry
from vante.config import Config
from vante.container_runner import Completed
from vante.doctor import Check, EffectiveConfig, Machine, Status, diagnose

pytestmark = pytest.mark.usefixtures("registry_specialists", "provider_key")


async def test_direct_is_reported_with_no_proxy(pinned: Registry, bare_project: Path) -> None:
    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert [(c.name, c.status, c.detail) for c in report.egress] == [
        ("direct", Status.OK, "selected; no proxy")
    ]


async def test_a_proxy_variable_in_the_environment_stops_every_direct_run(
    pinned: Registry, bare_project: Path
) -> None:
    env = {"HTTPS_PROXY": "http://corp-proxy:3128"}

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env=env),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    direct = check(report.egress, "direct")
    assert direct.status is Status.FAILED
    assert direct.detail.startswith("selected; HTTPS_PROXY is set, but the egress is direct")
    for adapter in ("dns", "subfinder"):
        assert check(report.adapters, adapter).detail == (
            "can't run: its egress profile direct can't be used (see Egress profiles)"
        )
    assert not report.ok


async def test_a_proxy_profile_is_checked_from_the_host_and_through_the_egress_forwarder(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli()
    network = proxy()

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=network, env={}),
        EffectiveConfig(config=proxied(), project=bare_project),
    )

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
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli()

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(reachable=False), env={}),
        EffectiveConfig(config=proxied(), project=bare_project),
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
    pinned: Registry, bare_project: Path, selected: str
) -> None:
    # Under direct, the proxy variable stops every run that sends traffic; under local, the
    # unreachable proxy does. Neither concerns email-domain.
    env = {"HTTPS_PROXY": "http://corp-proxy:3128"}

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(reachable=False), env=env),
        EffectiveConfig(config=proxied(profile=selected), project=bare_project),
    )

    assert check(report.adapters, "email-domain") == Check(
        name="email-domain", status=Status.OK, detail="can run without network"
    )
    assert check(report.adapters, "dns").status is Status.FAILED


async def test_a_proxy_the_forwarder_cant_reach_on_native_linux_gets_the_loopback_advice(
    pinned: Registry, bare_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    probe = Completed(exit_status=1, stdout="", stderr="host.docker.internal:3128: refused\n")
    containers = FakeContainerCli(daemon="Ubuntu 24.04.1 LTS\tci-runner", results={"exec": probe})

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=proxied(), project=bare_project),
    )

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
    pinned: Registry, bare_project: Path
) -> None:
    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(reachable=False), env={}),
        EffectiveConfig(config=proxied(profile="direct"), project=bare_project),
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
    pinned: Registry, bare_project: Path
) -> None:
    # dns, a native adapter, can use an https proxy; container adapters are pinned to direct.
    config = pinned_direct(proxied(url="https://proxy.corp.example:8443"))

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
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
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})
    config = pinned_direct(proxied())

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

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
    pinned: Registry, bare_project: Path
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
        Machine(containers=FakeContainerCli(), network=proxy(reachable=False), env={}),
        EffectiveConfig(config=Config.model_validate(data), project=bare_project),
    )

    assert check(report.egress, "local").status is Status.WARNING
    assert report.ok


async def test_a_short_proxy_password_doesnt_garble_vantes_own_messages(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})
    config = proxied(url="http://u:p@127.0.0.1:3128")

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    assert check(report.egress, "local").detail == (
        "selected; http://***@127.0.0.1:3128 is reachable from the host, but not from a "
        "container: the egress forwarder image isn't present locally; "
        "run `vante tools pull egress-forwarder`"
    )


async def test_an_adapter_that_cant_use_a_proxy_gets_the_direct_pin_hint(
    bare_project: Path, tmp_path: Path
) -> None:
    registry = pinned_holehe(tmp_path, required_keys="[]")

    report = await diagnose(
        registry,
        Machine(containers=FakeContainerCli(), network=proxy(), env={}),
        EffectiveConfig(config=proxied(), project=bare_project),
    )

    assert check(report.adapters, "holehe").detail == (
        "can't run: the holehe adapter can't run behind a proxy, but the egress profile local "
        "is selected for it; pin it to direct in the project config ([egress.adapters] holehe = "
        '"direct") to run it'
    )


async def test_under_podman_a_proxy_profile_stops_container_adapters_but_not_native_ones(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(info=PODMAN_INFO)
    config = proxied(cli="podman")

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    assert check(report.egress, "local").detail == (
        "selected; http://***@127.0.0.1:3128 is reachable from the host, but not from a "
        "container: vante doesn't support proxied container runs on Podman yet"
    )
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert check(report.adapters, "dns").status is Status.OK
    assert not any(c[:2] == ("network", "create") for c in containers.log)


async def test_an_https_proxy_profile_stops_container_adapters(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli()
    config = proxied(url="https://proxy.corp.example:8443")

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    assert "which container adapters can't use yet" in check(report.egress, "local").detail
    assert check(report.adapters, "subfinder").status is Status.FAILED
    assert check(report.adapters, "dns").status is Status.OK
    assert not any(c[:2] == ("network", "create") for c in containers.log)


async def test_a_missing_egress_forwarder_stops_container_adapters_under_a_proxy_profile(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={FORWARDER})

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=proxied(), project=bare_project),
    )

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


@pytest.mark.usefixtures("nonroot_uid")
async def test_cancelling_doctor_during_egress_teardown_finishes_rm_and_network_rm(
    pinned: Registry, bare_project: Path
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
        diagnose(
            pinned,
            Machine(containers=containers, network=proxy(), env={}),
            EffectiveConfig(config=proxied(), project=bare_project),
        )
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
