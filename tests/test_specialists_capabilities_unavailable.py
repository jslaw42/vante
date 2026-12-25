"""What makes an adapter unavailable to a specialist (ADR-0020, ADR-0021, ADR-0024)."""

from pathlib import Path
from typing import override

import pytest
from capabilities_support import (
    make_specialist,
    mapper_catalog,
    pinned_holehe_registry,
    proxied_config,
    registry_with_lock,
)
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_registry import FORWARDER_IMAGE as FORWARDER
from fake_registry import SUBFINDER_IMAGE as SUBFINDER
from fake_registry import (
    fixture_registry,
)
from keyring.backend import KeyringBackend
from pydantic import SecretStr

from vante.adapters.base import RunnerError
from vante.config import Config, ContainerSettings, EgressProfile, EgressSettings
from vante.container_runner import Completed, _daemon
from vante.schema import EntityType
from vante.specialists import (
    AdapterEnvironment,
    AdapterState,
    SpecialistCapabilities,
    bundled_specialists,
    specialist_capabilities,
)

pytestmark = pytest.mark.usefixtures("registry_specialists")

HOLEHE = "ghcr.io/jslaw42/vante-adapter-holehe@sha256:" + "cd" * 32


async def test_unpinned_container_adapter_is_unavailable(tmp_path: Path) -> None:
    registry = registry_with_lock(tmp_path, "[images]\n")
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli()

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=specialists
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason is not None
    assert "images.lock" in by_name["subfinder"].reason
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]
    assert [a.name for a in mapper.starting_allowlist] == ["dns", "crtsh", "rdap"]


async def test_missing_required_key_makes_adapter_unavailable_until_provided(
    tmp_path: Path, fake_keyring: KeyringBackend
) -> None:
    registry = pinned_holehe_registry(tmp_path, required_keys='["hibp"]')
    email_recon = make_specialist("email-recon", {EntityType.EMAIL}, ("holehe",))
    cli = FakeContainerCli()

    [without_key] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists={"email-recon": email_recon}
    )
    assert without_key.enabled is False
    assert without_key.adapters[0].state is AdapterState.UNAVAILABLE
    assert without_key.adapters[0].reason is not None
    assert "hibp" in without_key.adapters[0].reason

    config_with_key = Config(keys={"hibp": SecretStr("secret-key")})
    [from_config] = await specialist_capabilities(
        AdapterEnvironment(config_with_key, registry, cli), specialists={"email-recon": email_recon}
    )
    assert from_config.enabled is True
    assert from_config.adapters[0].state is AdapterState.RUNNABLE

    fake_keyring.set_password("vante", "keys.hibp", "from-keychain")
    [from_keychain] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists={"email-recon": email_recon}
    )
    assert from_keychain.enabled is True
    assert from_keychain.adapters[0].state is AdapterState.RUNNABLE


async def test_unproxyable_adapter_is_unavailable_behind_proxy_unless_pinned_direct(
    tmp_path: Path,
) -> None:
    registry = pinned_holehe_registry(tmp_path, required_keys="[]")
    email_recon = make_specialist("email-recon", {EntityType.EMAIL}, ("holehe",))
    cli = FakeContainerCli()

    [behind_proxy] = await specialist_capabilities(
        AdapterEnvironment(proxied_config(), registry, cli),
        specialists={"email-recon": email_recon},
    )
    assert behind_proxy.enabled is False
    assert behind_proxy.adapters[0].state is AdapterState.UNAVAILABLE
    assert behind_proxy.adapters[0].reason is not None
    assert "tor" in behind_proxy.adapters[0].reason

    [pinned_direct] = await specialist_capabilities(
        AdapterEnvironment(proxied_config(pins={"holehe": "direct"}), registry, cli),
        specialists={"email-recon": email_recon},
    )
    assert pinned_direct.enabled is True
    assert pinned_direct.adapters[0].state is AdapterState.RUNNABLE


async def test_proxied_container_adapter_needs_egress_forwarder_image(tmp_path: Path) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(missing_images={FORWARDER})

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(proxied_config(), registry, cli), specialists=specialists
    )
    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason is not None
    assert "egress-forwarder" in by_name["subfinder"].reason

    repo = "ghcr.io/jslaw42/vante-adapter"
    unpinned_forwarder = registry_with_lock(
        tmp_path,
        f'[images]\nsubfinder = "{repo}-subfinder:2.6.7-0123456789ab@sha256:{"ab" * 32}"\n',
    )
    [unpinned_cap] = await specialist_capabilities(
        AdapterEnvironment(proxied_config(), unpinned_forwarder, FakeContainerCli()),
        specialists=specialists,
    )
    sub = {a.name: a for a in unpinned_cap.adapters}["subfinder"]
    assert sub.state is AdapterState.UNAVAILABLE
    assert sub.reason is not None
    assert "egress-forwarder" in sub.reason


async def test_missing_container_cli_makes_container_adapters_unavailable_but_keeps_native() -> (
    None
):
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(not_installed=True)

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=specialists
    )

    assert mapper.enabled is True
    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason is not None
    assert "docker" in by_name["subfinder"].reason


async def test_dead_container_daemon_makes_container_adapters_unavailable_not_pullable() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    down = Completed(
        exit_status=1,
        stdout="",
        stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?\n",
    )
    # A dead daemon fails `image inspect` just as a missing image does.
    cli = FakeContainerCli(results={"info": down}, missing_images={SUBFINDER})

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=specialists
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "docker's daemon doesn't answer: Cannot connect to the Docker daemon at "
        "unix:///var/run/docker.sock. Is the docker daemon running?"
    )
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]


async def test_a_daemon_that_doesnt_answer_in_time_makes_container_adapters_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unbounded, a wedged daemon would hang even `vante inv new --seed`.
    monkeypatch.setattr(_daemon, "DAEMON_DEADLINE", 0.05)
    registry = fixture_registry()
    cli = FakeContainerCli(hanging={"info"})

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=mapper_catalog(registry)
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "docker's daemon doesn't answer: `docker info` took longer than 0.05 s"
    )
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]


async def test_https_proxy_makes_container_adapters_unavailable_but_keeps_native() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    config = Config(
        egress=EgressSettings(
            profile="corp", profiles={"corp": EgressProfile(url="https://proxy.example:8443")}
        )
    )

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(config, registry, FakeContainerCli()), specialists=specialists
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "container adapters can't use the https:// proxy of egress profile corp yet; pin it to "
        'an http:// or socks5h:// profile, or to direct: [egress.adapters] subfinder = "direct"'
    )


PODMAN_INFO = {
    "host": {"os": "linux", "security": {"rootless": True}},
    "version": {"Version": "5.6.1"},
}


@pytest.mark.parametrize("binary", ["podman", "/usr/local/bin/docker"])
async def test_proxy_profile_under_podman_makes_container_adapters_unavailable(
    binary: str,
) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(info=PODMAN_INFO)
    proxied = proxied_config().model_copy(
        update={"container": ContainerSettings(cli=binary)}, deep=True
    )

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(proxied, registry, cli), specialists=specialists
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["dns"].state is AdapterState.RUNNABLE
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        "vante doesn't support proxied container runs on Podman yet; pin it to direct: "
        '[egress.adapters] subfinder = "direct"'
    )

    pinned = proxied_config(pins={"subfinder": "direct"}).model_copy(
        update={"container": ContainerSettings(cli=binary)}, deep=True
    )
    [direct] = await specialist_capabilities(
        AdapterEnvironment(pinned, registry, cli), specialists=specialists
    )
    assert {a.name: a.state for a in direct.adapters}["subfinder"] is AdapterState.RUNNABLE


async def test_proxy_variable_under_direct_egress_makes_every_adapter_unavailable() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    env = {"HTTPS_PROXY": "http://corp:3128"}
    refusal = (
        "HTTPS_PROXY is set, but the egress is direct: the run would bypass that proxy and "
        "expose your address. Unset it, or define an egress profile for the proxy and select it."
    )

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, FakeContainerCli(), env=env), specialists=specialists
    )

    assert [(a.name, a.state, a.reason) for a in mapper.adapters] == [
        ("dns", AdapterState.UNAVAILABLE, refusal),
        ("subfinder", AdapterState.UNAVAILABLE, refusal),
        ("crtsh", AdapterState.UNAVAILABLE, refusal),
        ("rdap", AdapterState.UNAVAILABLE, refusal),
    ]
    assert mapper.enabled is False

    # A proxy profile ignores the variables, as `run_adapter` does.
    [proxied] = await specialist_capabilities(
        AdapterEnvironment(proxied_config(), registry, FakeContainerCli(), env=env),
        specialists=specialists,
    )
    assert [a.state for a in proxied.adapters] == [AdapterState.RUNNABLE] * 4


@pytest.mark.parametrize(
    "config", [Config(), proxied_config(pins={"email-domain": "tor"})], ids=["direct", "pinned"]
)
async def test_an_adapter_without_network_stays_runnable_whatever_the_egress(
    config: Config,
) -> None:
    email = make_specialist("email-recon", {EntityType.EMAIL}, ("email-domain",))
    env = {"HTTPS_PROXY": "http://corp:3128"}

    [recon] = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli(), env=env),
        specialists={"email-recon": email},
    )

    assert [(a.name, a.state) for a in recon.adapters] == [("email-domain", AdapterState.RUNNABLE)]


async def test_running_as_root_makes_container_adapters_unavailable_but_keeps_native() -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, FakeContainerCli(), uid=0), specialists=specialists
    )

    assert [(a.name, a.state, a.reason) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE, None),
        (
            "subfinder",
            AdapterState.UNAVAILABLE,
            "vante won't run the subfinder container as root (UID 0); run vante as your own user",
        ),
        ("crtsh", AdapterState.RUNNABLE, None),
        ("rdap", AdapterState.RUNNABLE, None),
    ]


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        (
            {"ServerErrors": [DAEMON_DOWN], "ServerVersion": ""},
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
        ),
        (
            {"ServerVersion": ""},
            "docker's daemon doesn't answer: `docker info` names no version",
        ),
    ],
)
async def test_daemon_errors_in_docker_info_make_container_adapters_unavailable(
    info: dict[str, object], reason: str
) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    # Docker CLIs before 28.1 report a dead daemon inside `info`'s JSON and exit 0.
    cli = FakeContainerCli(info=info, missing_images={SUBFINDER})

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=specialists
    )

    assert [(a.name, a.state, a.reason) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE, None),
        ("subfinder", AdapterState.UNAVAILABLE, reason),
        ("crtsh", AdapterState.RUNNABLE, None),
        ("rdap", AdapterState.RUNNABLE, None),
    ]


async def test_container_cli_failing_partway_makes_the_rest_unavailable(tmp_path: Path) -> None:
    registry = pinned_holehe_registry(tmp_path, required_keys="[]")
    mixed = make_specialist(
        "mixed", {EntityType.DOMAIN, EntityType.EMAIL}, ("dns", "subfinder", "holehe")
    )

    class FailingOnHolehe(FakeContainerCli):
        @override
        async def has_image(self, reference: str) -> bool:
            if reference == HOLEHE:
                raise RunnerError("docker stopped answering")
            return await super().has_image(reference)

    [cap] = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, FailingOnHolehe()), specialists={"mixed": mixed}
    )

    assert [(a.name, a.state, a.reason) for a in cap.adapters] == [
        ("dns", AdapterState.RUNNABLE, None),
        ("subfinder", AdapterState.RUNNABLE, None),
        ("holehe", AdapterState.UNAVAILABLE, "docker stopped answering"),
    ]


@pytest.mark.parametrize("binary", ["podman", "docker"])
async def test_an_info_that_isnt_json_makes_container_adapters_unavailable(binary: str) -> None:
    registry = fixture_registry()
    specialists = mapper_catalog(registry)
    cli = FakeContainerCli(results={"info": Completed(exit_status=0, stdout="not json", stderr="")})
    config = Config(container=ContainerSettings(cli=binary))

    [mapper] = await specialist_capabilities(
        AdapterEnvironment(config, registry, cli), specialists=specialists
    )

    by_name = {a.name: a for a in mapper.adapters}
    assert by_name["subfinder"].state is AdapterState.UNAVAILABLE
    assert by_name["subfinder"].reason == (
        f"{binary}'s daemon doesn't answer: `{binary} info` printed no JSON object"
    )


@pytest.mark.parametrize(
    ("cli", "expected_reason"),
    [
        (
            FakeContainerCli(
                results={"info": Completed(exit_status=1, stdout="", stderr=f"{DAEMON_DOWN}\n")},
                missing_images={SUBFINDER},
            ),
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
        ),
        (
            FakeContainerCli(not_installed=True, missing_images={SUBFINDER}),
            "the container CLI 'docker' isn't installed or isn't on PATH; "
            "install Docker, OrbStack, Colima or Podman, or set container.cli",
        ),
    ],
    ids=["daemon-not-running", "cli-missing"],
)
async def test_container_only_specialist_is_disabled_without_runtime(
    cli: FakeContainerCli, expected_reason: str
) -> None:
    registry = fixture_registry()
    catalog = {
        **bundled_specialists(registry),
        "sub-only": make_specialist("sub-only", {EntityType.DOMAIN}, ("subfinder",)),
    }

    caps = await specialist_capabilities(
        AdapterEnvironment(Config(), registry, cli), specialists=catalog
    )
    by_specialist = {c.specialist.name: c for c in caps}

    sub_only = by_specialist["sub-only"]
    assert sub_only.enabled is False
    assert sub_only.adapters[0].state is AdapterState.UNAVAILABLE
    assert sub_only.adapters[0].reason == expected_reason
    assert (
        sub_only.disabled_reason
        == f"no runnable or pullable adapters (subfinder: {expected_reason})"
    )
    assert sub_only.proposing_allowlist == ()
    assert sub_only.starting_allowlist == ()
    assert sub_only.effective_accepts == frozenset()

    mapper = by_specialist["infra-mapper"]
    assert mapper.enabled is True
    assert mapper.disabled_reason is None
    assert [(a.name, a.state) for a in mapper.adapters] == [
        ("dns", AdapterState.RUNNABLE),
        ("subfinder", AdapterState.UNAVAILABLE),
        ("crtsh", AdapterState.RUNNABLE),
        ("rdap", AdapterState.RUNNABLE),
    ]
    assert [a.name for a in mapper.proposing_allowlist] == ["dns", "crtsh", "rdap"]


async def test_web_search_is_unavailable_without_a_search_instance() -> None:
    specialist = make_specialist("email-recon", {EntityType.EMAIL}, ("web-search",))

    async def capability(config: Config) -> SpecialistCapabilities:
        [cap] = await specialist_capabilities(
            AdapterEnvironment(config, fixture_registry(), FakeContainerCli(), env={}),
            specialists={"email-recon": specialist},
        )
        return cap

    without = await capability(Config())
    assert [(a.name, a.state) for a in without.adapters] == [
        ("web-search", AdapterState.UNAVAILABLE)
    ]
    assert "[search] url" in (without.adapters[0].reason or "")
    assert not without.proposing_allowlist
    assert "[search] url" in (without.disabled_reason or "")

    configured = Config.model_validate({"search": {"url": "http://localhost:8888"}})
    with_url = await capability(configured)
    assert [a.name for a in with_url.proposing_allowlist] == ["web-search"]
