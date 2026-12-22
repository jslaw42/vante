"""`vante tools pull|list|info`: the analyst's view of adapters and their images (ADR-0020).

The commands run against the fixture registry, and the container CLI is a fake that never
runs Docker.
"""

import os
import platform
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_registry import KNOWN_ADAPTERS
from typer.testing import CliRunner

import vante
from vante import cli
from vante.adapters.dns import DnsAdapter
from vante.adapters.registry import load_registry
from vante.cli import app

runner = CliRunner()

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "1" * 64


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    """No real global config or `VANTE_*` variables, the fixture registry and a wide table."""
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(
            adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
        ),
    )


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    """A container CLI that has none of the pinned images yet."""
    fake = FakeContainerCli(missing_images={SUBFINDER, FORWARDER})
    monkeypatch.setattr(cli, "container_cli", lambda: fake)
    return fake


def rows(output: str) -> dict[str, list[str]]:
    """A table's rows by their first cell, split into words without the column rules."""
    lines = [[word for word in line.split() if word not in "│┃"] for line in output.splitlines()]
    return {words[0]: words for words in lines if words}


def test_list_shows_each_adapter_its_kind_scope_types_and_whether_it_is_pulled(
    containers: FakeContainerCli,
) -> None:
    containers.missing_images.discard(SUBFINDER)

    result = runner.invoke(app, ["tools", "list"])

    assert result.exit_code == 0, result.output
    table = rows(result.stdout)
    assert table["Name"] == ["Name", "Kind", "Scope", "Accepts", "→", "Produces", "Pulled", "Size"]
    assert table["dns"] == [
        "dns",
        "native",
        "passive",
        "domain",
        "→",
        "domain,",
        "ip",
        "built",
        "in",
        "-",
    ]
    assert table["holehe"] == [
        "holehe", "container", "passive", "email", "→", "account", "not", "pinned", "-"
    ]  # fmt: skip
    assert table["subfinder"] == [
        "subfinder",
        "container",
        "passive",
        "domain",
        "→",
        "domain,",
        "ip",
        "yes",
        "size",
        "unknown",
    ]
    assert containers.pulls == []


def test_list_says_no_for_an_image_that_isnt_pulled(containers: FakeContainerCli) -> None:
    result = runner.invoke(app, ["tools", "list"])

    assert result.exit_code == 0, result.output
    assert rows(result.stdout)["subfinder"][-3:] == ["no", "size", "unknown"]


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("x86_64", ["31.5", "MB"]),
        ("aarch64", ["29.9", "MB"]),
        ("arm64", ["29.9", "MB"]),
        ("riscv64", ["size", "unknown"]),
    ],
)
def test_list_shows_download_size_for_the_hosts_architecture(
    tmp_path: Path,
    containers: FakeContainerCli,
    monkeypatch: pytest.MonkeyPatch,
    machine: str,
    expected: list[str],
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(
        (REGISTRY_FIXTURES / "images.lock").read_text()
        + "\n[sizes.subfinder]\namd64 = 31457280\narm64 = 29884416\n"
    )
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock),
    )
    monkeypatch.setattr(platform, "machine", lambda: machine)

    result = runner.invoke(app, ["tools", "list"])

    assert result.exit_code == 0, result.output
    assert rows(result.stdout)["subfinder"][-2:] == expected


def test_pull_pulls_every_pinned_image_by_digest_and_shows_sizes(
    containers: FakeContainerCli,
) -> None:
    containers.sizes = {SUBFINDER: 42_100_000, FORWARDER: 12_000_000}

    result = runner.invoke(app, ["tools", "pull"])

    assert result.exit_code == 0, result.output
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert result.stdout == (
        f"egress-forwarder: pulling {FORWARDER}\n"
        "egress-forwarder: pulled, 12.0 MB\n"
        "maigret: already pulled, 100.0 MB\n"
        f"subfinder: pulling {SUBFINDER}\n"
        "subfinder: pulled, 42.1 MB\n"
        "holehe: images.lock pins no image for it yet, so there is nothing to pull\n"
        "3 images, 154.1 MB in total\n"
    )


def test_pull_shows_the_container_clis_progress_indented(
    containers: FakeContainerCli,
) -> None:
    containers.pull_output = ("ab12: Pulling fs layer", "ab12: Pull complete")

    result = runner.invoke(app, ["tools", "pull", "subfinder"])

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        f"subfinder: pulling {SUBFINDER}\n"
        "  ab12: Pulling fs layer\n"
        "  ab12: Pull complete\n"
        "subfinder: pulled, 100.0 MB\n"
        "1 image, 100.0 MB in total\n"
    )


@pytest.mark.parametrize(
    "extra_args", ['["--platform", "linux/amd64"]', '["--label", "x=y", "--platform=linux/amd64"]']
)
def test_pull_uses_the_platform_container_runs_ask_for(
    containers: FakeContainerCli, monkeypatch: pytest.MonkeyPatch, extra_args: str
) -> None:
    # A pull for the host's platform would leave `docker run --platform` without its image.
    monkeypatch.setenv("VANTE_CONTAINER__EXTRA_ARGS", extra_args)

    result = runner.invoke(app, ["tools", "pull", "subfinder"])

    assert result.exit_code == 0, result.output
    assert containers.pull_platforms == ["linux/amd64"]


def test_pull_without_a_platform_leaves_it_to_the_container_cli(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["tools", "pull", "subfinder"])

    assert result.exit_code == 0, result.output
    assert containers.pull_platforms == [None]


def test_pull_leaves_an_image_that_is_already_pulled_alone(
    containers: FakeContainerCli,
) -> None:
    containers.missing_images.discard(FORWARDER)
    containers.sizes = {FORWARDER: 1_500_000_000}

    result = runner.invoke(app, ["tools", "pull"])

    assert result.exit_code == 0, result.output
    assert containers.pulls == [SUBFINDER]
    assert "egress-forwarder: already pulled, 1.5 GB\n" in result.stdout
    assert result.stdout.endswith("3 images, 1.7 GB in total\n")


def test_pull_with_names_pulls_only_those(containers: FakeContainerCli) -> None:
    result = runner.invoke(app, ["tools", "pull", "subfinder"])

    assert result.exit_code == 0, result.output
    assert containers.pulls == [SUBFINDER]
    assert result.stdout == (
        f"subfinder: pulling {SUBFINDER}\nsubfinder: pulled, 100.0 MB\n1 image, 100.0 MB in total\n"
    )


def test_pull_can_name_the_egress_forwarder_which_isnt_an_adapter(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["tools", "pull", "egress-forwarder"])

    assert result.exit_code == 0, result.output
    assert containers.pulls == [FORWARDER]


def test_pulling_a_native_adapter_says_there_is_nothing_to_pull(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["tools", "pull", "dns"])

    assert result.exit_code == 0, result.output
    assert containers.pulls == []
    assert result.stdout == "dns: a native adapter, built into vante, so there is nothing to pull\n"


def test_pulling_an_adapter_without_a_pin_is_an_error_naming_it(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["tools", "pull", "holehe", "subfinder"])

    assert result.exit_code == 1
    assert containers.pulls == [SUBFINDER]
    assert result.stderr == (
        "error: holehe: images.lock pins no image for it yet, so there is nothing to pull\n"
    )


def test_pulling_an_unknown_name_is_an_error_and_pulls_nothing(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["tools", "pull", "subfinder", "whois"])

    assert result.exit_code == 1
    assert containers.pulls == []
    assert result.stderr == (
        "error: no adapter or image named 'whois'; "
        "known: companies-house, crtsh, dns, egress-forwarder, email-domain, gleif, holehe, "
        "maigret, rdap, subfinder, "
        "web-search\n"
    )


def test_a_failed_pull_is_reported_and_the_other_images_are_still_pulled(
    containers: FakeContainerCli,
) -> None:
    containers.pull_errors = {FORWARDER: f"pulling {FORWARDER} failed with status 1"}

    result = runner.invoke(app, ["tools", "pull"])

    assert result.exit_code == 1
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert result.stderr == f"error: egress-forwarder: pulling {FORWARDER} failed with status 1\n"
    assert "subfinder: pulled, 100.0 MB\n" in result.stdout
    assert result.stdout.endswith("\n2 images, 200.0 MB in total\n")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


def test_info_shows_the_manifest_image_limits_with_their_layer_and_hardening_exceptions(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = project / "vante.toml"
    config.write_text(
        config.read_text() + '\n[adapters.subfinder.limits]\ncpus = 2\nmemory = "1.5g"\n'
    )
    monkeypatch.setenv("VANTE_ADAPTERS__SUBFINDER__LIMITS__TIMEOUT", "120")

    result = runner.invoke(app, ["tools", "info", "subfinder"])

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "subfinder: a container adapter\n"
        "  version        2.6.7\n"
        "  scope          passive\n"
        "  accepts        domain\n"
        "  produces       domain, ip\n"
        "  batch          yes\n"
        "  proxy          yes\n"
        "  required keys  none\n"
        "  image          ghcr.io/jslaw42/vante-adapter-subfinder:2.6.7-0123456789ab"
        f"@sha256:{'ab' * 32}\n"
        "  download size  size unknown\n"
        "  egress         direct, the default\n"
        "Limits:\n"
        f"  memory      1.5g   set by project config {config}\n"
        f"  cpus        2      set by project config {config}\n"
        "  pids        128    manifest default\n"
        "  tmpfs_size  64m    manifest default\n"
        "  timeout     120 s  set by VANTE_ADAPTERS__SUBFINDER__LIMITS__TIMEOUT\n"
        "Hardening exceptions: none\n"
    )


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("x86_64", "31.5 MB"),
        ("aarch64", "29.9 MB"),
        ("arm64", "29.9 MB"),
        ("riscv64", "size unknown"),
    ],
)
def test_info_shows_download_size_for_the_hosts_architecture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str, expected: str
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(
        (REGISTRY_FIXTURES / "images.lock").read_text()
        + "\n[sizes.subfinder]\namd64 = 31457280\narm64 = 29884416\n"
    )
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock),
    )
    monkeypatch.setattr(platform, "machine", lambda: machine)

    result = runner.invoke(app, ["tools", "info", "subfinder"])

    assert result.exit_code == 0, result.output
    assert f"  download size  {expected}\n" in result.stdout


def test_info_shows_an_egress_pin_and_the_layer_that_set_it(project: Path) -> None:
    config = project / "vante.toml"
    config.write_text(config.read_text() + '\n[egress.adapters]\nsubfinder = "direct"\n')

    result = runner.invoke(app, ["tools", "info", "subfinder"])

    assert result.exit_code == 0, result.output
    assert f"  egress         direct, pinned by project config {config}\n" in result.stdout


def test_info_inside_an_investigation_applies_its_config(
    project: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    assert runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"]).exit_code == 0
    config = project / "investigations" / "acme" / "vante.toml"
    config.write_text(config.read_text() + '\n[adapters.subfinder.limits]\nmemory = "2g"\n')

    outside = runner.invoke(app, ["tools", "info", "subfinder"])
    monkeypatch.chdir(config.parent)
    inside = runner.invoke(app, ["tools", "info", "subfinder"])

    assert outside.exit_code == 0, outside.output
    assert "  memory      512m   manifest default\n" in outside.stdout
    # `dev run` from the project root may use an investigation's config: say it isn't shown.
    assert outside.stdout.endswith(
        "Investigation configs aren't applied here; run it inside investigations/<name> "
        "to include one (investigations: acme)\n"
    )
    assert inside.exit_code == 0, inside.output
    assert f"  memory      2g     set by investigation config {config}\n" in inside.stdout
    assert "Investigation configs aren't applied here" not in inside.stdout


def test_info_in_a_project_without_investigations_says_nothing_about_them(project: Path) -> None:
    result = runner.invoke(app, ["tools", "info", "subfinder"])

    assert result.exit_code == 0, result.output
    assert "Investigation configs" not in result.stdout


def test_info_from_a_directory_that_no_longer_exists_is_an_error_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()

    result = runner.invoke(app, ["tools", "info", "subfinder"])

    assert result.exit_code == 1
    assert result.stderr.startswith("error: ")


def test_info_on_an_adapter_without_a_pin_says_it_cant_run_and_still_shows_its_limits() -> None:
    result = runner.invoke(app, ["tools", "info", "holehe"])

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "holehe: a container adapter\n"
        "  version        unknown\n"
        "  scope          passive\n"
        "  accepts        email\n"
        "  produces       account\n"
        "  batch          no\n"
        "  proxy          no\n"
        "  required keys  hibp\n"
        "  image          none: images.lock pins no image for it yet, so it can't run\n"
        "  egress         direct, the default\n"
        "Limits:\n"
        "  memory      1g     manifest default\n"
        "  cpus        2      manifest default\n"
        "  pids        256    manifest default\n"
        "  tmpfs_size  128m   manifest default\n"
        "  timeout     600 s  manifest default\n"
        "Hardening exceptions: none\n"
    )


def test_info_on_a_native_adapter_shows_its_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VANTE_EGRESS__ADAPTERS__DNS", "direct")

    result = runner.invoke(app, ["tools", "info", "dns"])

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "dns: a native adapter, built into vante\n"
        f"  version        {vante.__version__}\n"
        "  scope          passive\n"
        "  accepts        domain\n"
        "  produces       domain, ip\n"
        "  batch          yes\n"
        "  proxy          yes\n"
        "  required keys  none\n"
        "  timeout        120 s\n"
        "  egress         direct, pinned by VANTE_EGRESS__ADAPTERS__DNS\n"
    )


def test_info_on_an_adapter_without_network_shows_no_egress_whatever_is_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VANTE_EGRESS__ADAPTERS__EMAIL-DOMAIN", "direct")

    result = runner.invoke(app, ["tools", "info", "email-domain"])

    assert result.exit_code == 0, result.output
    assert result.stdout.endswith("  egress         none: it sends no network traffic\n")


TERMS = "No commercial use without a paid licence. Credit the source."


@pytest.mark.parametrize("name", ["subfinder", "holehe"])
def test_info_shows_the_terms_a_container_adapters_manifest_states_pinned_or_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    adapters = shutil.copytree(REGISTRY_FIXTURES / "adapters", tmp_path / "adapters")
    manifest = adapters / name / "manifest.toml"
    manifest.write_text(f'terms = "{TERMS}"\n' + manifest.read_text())
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(adapters_dir=adapters, lock=REGISTRY_FIXTURES / "images.lock"),
    )

    result = runner.invoke(app, ["tools", "info", name])

    assert result.exit_code == 0, result.output
    assert f"  terms          {TERMS}\n" in result.stdout


def test_info_shows_the_terms_a_native_adapters_manifest_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DnsAdapter, "manifest", replace(DnsAdapter.manifest, terms=TERMS))

    result = runner.invoke(app, ["tools", "info", "dns"])

    assert result.exit_code == 0, result.output
    assert f"  terms          {TERMS}\n" in result.stdout


def test_info_on_an_unknown_name_is_an_error_naming_the_known_adapters() -> None:
    result = runner.invoke(app, ["tools", "info", "whois"])

    assert result.exit_code == 1
    assert result.stderr == f"error: no adapter named 'whois'; known adapters: {KNOWN_ADAPTERS}\n"
