"""Which adapters and specialists `vante doctor` says can run, and why not the others.

The container CLI is a fake that never runs Docker, and proxies are fake networks, so
nothing touches the network.
"""

from pathlib import Path

import pytest
from conftest import MemoryKeyring
from doctor_support import check, pinned_holehe, statuses
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_registry import SUBFINDER_IMAGE as SUBFINDER
from keyring.backend import KeyringBackend

from vante.adapters.registry import Registry
from vante.config import Config
from vante.container_runner import Completed
from vante.doctor import Check, EffectiveConfig, Machine, Report, Status, diagnose
from vante.schema import EntityType
from vante.specialists import Specialist, bundled_specialists

pytestmark = pytest.mark.usefixtures("registry_specialists", "provider_key")


async def test_with_a_working_docker_every_pinned_adapter_can_run_direct(
    registry: Registry, bare_project: Path
) -> None:
    report = await diagnose(
        registry,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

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


async def test_a_native_adapter_without_its_key_cant_run_and_says_where_to_put_it(
    registry: Registry, bare_project: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.delete_password("vante", "keys.companies_house")

    report = await diagnose(
        registry,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    companies_house = check(report.adapters, "companies-house")
    assert companies_house.status is Status.FAILED
    assert "VANTE_KEYS__COMPANIES_HOUSE" in companies_house.detail
    assert check(report.adapters, "dns").status is Status.OK


@pytest.fixture
def needs_a_key(tmp_path: Path) -> Registry:
    """A registry whose one container adapter, holehe, is pinned and needs the hibp key."""
    return pinned_holehe(tmp_path, required_keys='["hibp"]')


async def test_an_adapter_whose_required_key_isnt_set_anywhere_cant_run(
    needs_a_key: Registry, bare_project: Path
) -> None:
    report = await diagnose(
        needs_a_key,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert check(report.adapters, "holehe").detail == (
        "can't run: it needs the hibp key; set [keys] hibp in the global config or "
        "VANTE_KEYS__HIBP, or store it in the OS keychain (service vante, account keys.hibp)"
    )


async def test_a_required_key_in_the_os_keychain_lets_the_adapter_run(
    needs_a_key: Registry, bare_project: Path, fake_keyring: KeyringBackend
) -> None:
    fake_keyring.set_password("vante", "keys.hibp", "hibp-key-from-keychain")

    report = await diagnose(
        needs_a_key,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
    )

    assert check(report.adapters, "holehe").detail == "can run"


async def test_a_required_key_in_the_config_lets_the_adapter_run(
    needs_a_key: Registry, bare_project: Path
) -> None:
    config = Config.model_validate({"keys": {"hibp": "hibp-key-from-config"}})

    report = await diagnose(
        needs_a_key,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=config, project=bare_project),
    )

    assert check(report.adapters, "holehe").detail == "can run"


def _specialist(name: str, accepts: set[EntityType], *adapters: str) -> Specialist:
    return Specialist(
        name=name,
        description=f"{name} specialist",
        accepts=frozenset(accepts),
        adapters=adapters,
        prompt=f"Run {', '.join(adapters)} and report.",
    )


async def test_doctor_reports_enabled_specialists_without_extra_docker_calls(
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli()
    catalog = {
        "infra-mapper": bundled_specialists(pinned)["infra-mapper"],
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
        specialists=catalog,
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
    bare_project: Path,
    containers: FakeContainerCli,
    expected_reason: str,
    expected_info_calls: int,
) -> None:
    catalog = {
        **bundled_specialists(pinned),
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
        specialists=catalog,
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
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(missing_images={SUBFINDER})
    catalog = {
        **bundled_specialists(pinned),
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
        specialists=catalog,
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
    needs_a_key: Registry, bare_project: Path
) -> None:
    catalog = {
        "email-recon": _specialist("email-recon", {EntityType.EMAIL}, "holehe"),
    }

    report = await diagnose(
        needs_a_key,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=bare_project),
        specialists=catalog,
    )

    email = check(report.specialists, "email-recon")
    assert email.status is Status.WARNING
    assert email.detail == (
        "disabled, proposes nothing: no runnable or pullable adapters "
        "(holehe: missing required key: hibp)"
    )


async def test_doctor_marks_config_deselected_specialist_skipped_without_failing_report(
    pinned: Registry, bare_project: Path
) -> None:
    catalog = {
        **bundled_specialists(pinned),
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }
    config = Config(specialists=("infra-mapper",))

    report = await diagnose(
        pinned,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(
            config=config,
            project=bare_project,
            source=lambda key: "project config /case/vante.toml" if key == "specialists" else None,
        ),
        specialists=catalog,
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
    pinned: Registry, bare_project: Path
) -> None:
    containers = FakeContainerCli(context_host="tcp://analyst:hunter22@build.example:2376")
    catalog = {
        "sub-only": _specialist("sub-only", {EntityType.DOMAIN}, "subfinder"),
    }

    report = await diagnose(
        pinned,
        Machine(containers=containers, env={}),
        EffectiveConfig(config=Config(), project=bare_project),
        specialists=catalog,
    )

    sub_only = check(report.specialists, "sub-only")
    assert sub_only.status is Status.WARNING
    assert "remote Docker contexts" in sub_only.detail
    assert "hunter22" not in sub_only.detail
    assert not [c for c in containers.log if c[0] != "context"]


async def test_web_search_warns_that_it_cant_run_without_a_search_instance(
    registry: Registry,
) -> None:
    report = await diagnose(
        registry,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=Config(), project=None),
    )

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

    report = await diagnose(
        registry,
        Machine(containers=FakeContainerCli(), env={}),
        EffectiveConfig(config=config, project=None),
    )

    assert check(report.adapters, "web-search").status is Status.OK
    assert "secretpass" not in repr(report)
    assert "search.example" not in repr(report)
