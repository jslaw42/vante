"""What `vante doctor` says about the LLM's egress and its provider's key.

The container CLI is a fake that never runs Docker, and proxies are fake networks, so
nothing touches the network.
"""

from pathlib import Path

import pytest
from cli_support import ACCOUNT
from conftest import MemoryKeyring
from doctor_support import check, proxied, proxy, statuses
from fake_containers import FakeContainerCli
from fake_registry import FORWARDER_IMAGE as FORWARDER

from vante.adapters.registry import Registry
from vante.config import Config, load_config
from vante.doctor import Check, EffectiveConfig, Machine, Status, diagnose

pytestmark = pytest.mark.usefixtures("registry_specialists", "provider_key")


async def test_doctor_reports_direct_llm_egress_by_default_even_when_adapters_use_a_proxy(
    pinned: Registry, bare_project: Path
) -> None:
    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(), env={}),
        EffectiveConfig(config=proxied(), project=bare_project),
    )

    assert check(report.llm, "egress") == Check(
        name="egress", status=Status.OK, detail="direct: no proxy"
    )
    assert report.ok


async def test_doctor_reports_reachable_llm_proxy_independent_of_container_proxy_support(
    pinned: Registry, bare_project: Path
) -> None:
    config = Config.model_validate(
        {
            "egress": {"profiles": {"corp": {"url": "socks5h://analyst:s3cret@proxy.corp:8443"}}},
            "llm": {"egress": "corp"},
        }
    )
    containers = FakeContainerCli(missing_images={FORWARDER})

    report = await diagnose(
        pinned,
        Machine(containers=containers, network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    llm_egress = check(report.llm, "egress")
    assert llm_egress.status is Status.OK
    assert llm_egress.detail == "corp: socks5h://***@proxy.corp:8443 is reachable from the host"
    assert "s3cret" not in llm_egress.detail
    assert check(report.egress, "corp").status is Status.WARNING
    assert report.ok


async def test_doctor_fails_when_llm_egress_proxy_is_unreachable(
    pinned: Registry, bare_project: Path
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
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(reachable=False), env={}),
        EffectiveConfig(config=config, project=bare_project),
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
    pinned: Registry, bare_project: Path
) -> None:
    env = {"HTTPS_PROXY": "http://corp-proxy:3128"}

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(), env=env),
        EffectiveConfig(config=proxied(), project=bare_project),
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
    pinned: Registry, bare_project: Path, scheme: str
) -> None:
    config = Config.model_validate(
        {
            "egress": {"profiles": {"corp": {"url": f"{scheme}://user:s3cret@proxy.corp:8443"}}},
            "llm": {"egress": "corp"},
        }
    )
    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    result = check(report.llm, "egress")
    assert result.status is Status.FAILED
    assert "corp" in result.detail
    assert "socks5h" in result.detail
    assert "s3cret" not in result.detail
    assert not report.ok


async def test_a_missing_provider_key_is_a_warning_that_points_at_setup(
    pinned: Registry, bare_project: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.delete_password("vante", ACCOUNT)
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(bare_project / "xdg"),
            "VANTE_PROVIDERS__GATEWAY__BASE_URL": "https://gateway.example/v1",
            "VANTE_MODELS__LEAD": "gateway:big-model",
        }
    )

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), network=proxy(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    missing = check(report.llm, "gateway")
    assert missing.status is Status.WARNING
    assert "run `vante setup`" in missing.detail
    assert report.ok
