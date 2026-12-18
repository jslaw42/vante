"""`vante setup`: a fresh machine to ready in one step, as the analyst runs it (ADR-0025).

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

import logging
import os
import tomllib
from pathlib import Path
from typing import Any

import httpx
import keyring
import pytest
from fake_containers import FakeContainerCli
from fake_provider import FakeProvider
from fake_proxy import FakeProxy, Tunnel
from keyring.backends import fail
from typer.testing import CliRunner

from vante import cli, llm
from vante.adapters.registry import Registry, load_registry
from vante.cli import app
from vante.config import Config, ModelRole

runner = CliRunner()

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "1" * 64
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
KEY = "sk-ant-api03-fake-key-for-tests-0123456789"
ACCOUNT = "providers.anthropic.api_key"


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or `VANTE_*` variables, a registry with sizes, a wide table."""
    for name in list(os.environ):
        if name.startswith(("VANTE_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)
    lock = tmp_path / "images.lock"
    lock.write_text(
        (REGISTRY_FIXTURES / "images.lock").read_text()
        + "\n[sizes.egress-forwarder]\namd64 = 12_300_000\narm64 = 12_300_000\n"
        + "\n[sizes.subfinder]\namd64 = 45_600_000\narm64 = 45_600_000\n"
    )

    def registry() -> Registry:
        return load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock)

    monkeypatch.setattr(cli, "adapter_registry", registry)


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    fake = FakeContainerCli(missing_images={FORWARDER, SUBFINDER})
    monkeypatch.setattr(cli, "container_cli", lambda: fake)
    return fake


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    fake = FakeProvider()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def global_config(tmp_path: Path) -> Path:
    return tmp_path / "xdg" / "vante" / "config.toml"


def lines(output: str) -> list[str]:
    return [" ".join(line.split()) for line in output.splitlines()]


def test_setup_checks_the_runtime_pulls_images_stores_a_verified_key_and_writes_models(
    containers: FakeContainerCli,
    provider: FakeProvider,
    global_config: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        "Container runtime",
        "✓ docker found; the daemon answers (OrbStack, version 29.8.2)",
        "Images",
        "egress-forwarder 12.3 MB",
        "subfinder 45.6 MB",
        "2 images to pull, 57.9 MB to download",
        "✓ images pulled 2 images",
        "LLM provider",
        f"✓ anthropic the key works; stored in the OS keychain (service vante, account {ACCOUNT})",
        "Global config",
        f"✓ models wrote the defaults for lead, specialist and report to {global_config}",
        "vante is ready.",
    ):
        assert line in shown, line
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert provider.api_keys() == [KEY]
    assert provider.requests[0].url.path == "/v1/messages/count_tokens"
    assert tomllib.loads(global_config.read_text())["models"] == {
        "lead": "anthropic:claude-sonnet-5-5",
        "specialist": "anthropic:claude-haiku-5-5",
        "report": "anthropic:claude-sonnet-5-5",
    }
    assert KEY not in result.output
    assert KEY not in global_config.read_text()
    assert global_config.stat().st_mode & 0o777 == 0o600
    assert KEY not in caplog.text


def test_a_second_run_shows_what_is_done_and_asks_nothing(
    containers: FakeContainerCli, provider: FakeProvider, global_config: Path
) -> None:
    assert runner.invoke(app, ["setup"], input=f"y\n{KEY}\n").exit_code == 0
    written = global_config.read_text()
    containers.pulls.clear()
    provider.requests.clear()

    result = runner.invoke(app, ["setup"], input="")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        "✓ images all 2 pinned images are pulled",
        f"✓ anthropic a key is configured, from the OS keychain (service vante, account {ACCOUNT})",
        f"✓ models {global_config} names a model for every role",
        "vante is ready.",
    ):
        assert line in shown, line
    assert "?" not in result.output
    assert containers.pulls == []
    assert provider.requests == []
    assert global_config.read_text() == written


def test_minimal_skips_the_images_but_still_checks_the_runtime_and_stores_the_key(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "✓ docker found; the daemon answers (OrbStack, version 29.8.2)" in shown
    assert "- images skipped (--minimal); `vante tools pull` pulls them when you want them" in shown
    assert containers.pulls == []
    assert containers.inspected == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_yes_pulls_without_asking_but_still_asks_for_the_key(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    result = runner.invoke(app, ["setup", "--yes"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert "Pull them now? [Y/n]: y (--yes)" in result.output
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_declining_the_pull_leaves_the_images_for_later(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    result = runner.invoke(app, ["setup"], input=f"n\n{KEY}\n")

    assert result.exit_code == 0, result.output
    assert "! images not pulled; `vante tools pull` pulls them when you want them" in lines(
        result.output
    )
    assert containers.pulls == []


def test_an_image_without_a_recorded_size_is_shown_as_size_unknown(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(lock.read_text().split("\n[sizes.subfinder]")[0])

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "subfinder size unknown" in shown
    assert "2 images to pull, 12.3 MB to download plus subfinder, whose size is unknown" in shown


def test_a_failed_pull_says_so_and_exits_1(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    containers.pull_errors = {SUBFINDER: "manifest unknown"}

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert (
        "✗ images couldn't pull subfinder: manifest unknown; run `vante tools pull` to try again"
        in shown
    )
    assert "Setup isn't finished; see what failed above." in shown


def test_pull_progress_and_errors_are_shown_redacted(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "fixture-pull-secret-11"  # noqa: S105 -- a fake key
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    containers.pull_output = [f"auth to registry as {secret}"]
    containers.pull_errors = {SUBFINDER: f"denied for {secret}"}

    result = runner.invoke(app, ["setup", "--no-verify"], input=f"y\n{KEY}\n")

    assert result.exit_code == 1, result.output
    assert secret not in result.output
    shown = lines(result.output)
    assert "auth to registry as [REDACTED:keys.demo]" in shown
    assert "✗ images couldn't pull subfinder: denied for [REDACTED:keys.demo]; run " in (
        result.output
    )


def test_without_a_usable_runtime_setup_gives_doctors_advice_and_exits_1(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    containers.not_installed = True

    result = runner.invoke(app, ["setup"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert (
        "✗ docker the container CLI 'docker' isn't installed or isn't on PATH; "
        "install Docker, OrbStack, Colima or Podman, or set container.cli"
    ) in shown
    assert "- images not pulled: no usable container runtime" in shown
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_a_key_the_provider_refuses_is_not_stored(
    containers: FakeContainerCli, provider: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    provider.status = 401

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert "✗ anthropic not stored: the provider refused the key" in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) is None
    assert KEY not in result.output
    assert KEY not in caplog.text


@pytest.fixture
def llm_proxy(monkeypatch: pytest.MonkeyPatch, global_config: Path) -> FakeProxy:
    """A SOCKS proxy `llm.egress` names, which every chat model `vante.llm` builds connects to.

    `chat_model` stays real: key resolution, the reachability check and the proxied transport
    all run, only the network under them is this fake.
    """
    global_config.parent.mkdir(parents=True)
    global_config.write_text(
        '[llm]\negress = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n'
    )
    proxy = FakeProxy(
        lambda request: httpx.Response(200, json={"input_tokens": 9}), protocol="socks5"
    )
    real = llm.chat_model

    def over_the_fake_network(role: ModelRole | str, config: Config, **kwargs: Any) -> Any:
        return real(role, config, network=proxy.sync_backend(), **kwargs)

    monkeypatch.setattr(llm, "chat_model", over_the_fake_network)
    return proxy


def test_verification_goes_through_the_llm_egress_proxy(
    containers: FakeContainerCli, llm_proxy: FakeProxy
) -> None:
    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        f"✓ anthropic the key works; stored in the OS keychain (service vante, account {ACCOUNT})"
    ) in lines(result.output)
    assert set(llm_proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert llm_proxy.tunnels == [Tunnel(host="api.anthropic.com", port=443, by_name=True)]
    assert llm_proxy.credentials == [("analyst", "pr0xy-pa55")]
    assert [(r.url.host, r.url.path) for r in llm_proxy.requests] == [
        ("api.anthropic.com", "/v1/messages/count_tokens")
    ]
    assert llm_proxy.requests[0].headers["authorization"] == f"Bearer {KEY}"
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_verification_fails_closed_when_the_llm_egress_proxy_is_down(
    containers: FakeContainerCli, llm_proxy: FakeProxy
) -> None:
    llm_proxy.reachable = False

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert any(
        line.startswith("✗ anthropic not stored: the egress profile tor can't reach its proxy")
        and "refused rather than sent direct" in line
        for line in shown
    ), shown
    assert llm_proxy.tcp_connects == [("127.0.0.1", 9050)]
    assert llm_proxy.requests == []
    assert keyring.get_password("vante", ACCOUNT) is None
    assert KEY not in result.output
    assert "pr0xy-pa55" not in result.output


def test_verification_names_the_llm_egress_when_the_proxy_drops_after_the_check(
    containers: FakeContainerCli, llm_proxy: FakeProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    over_the_proxy = llm.chat_model

    def then_the_proxy_drops(role: ModelRole | str, config: Config, **kwargs: Any) -> Any:
        model = over_the_proxy(role, config, **kwargs)
        llm_proxy.reachable = False
        return model

    monkeypatch.setattr(llm, "chat_model", then_the_proxy_drops)

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ anthropic not stored: couldn't reach https://api.anthropic.com through the egress "
        "profile tor; check your connection, or run `vante setup --no-verify` to store the key "
        "without checking it"
    ) in lines(result.output)
    assert set(llm_proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert llm_proxy.requests == []
    assert keyring.get_password("vante", ACCOUNT) is None


def test_no_verify_stores_the_key_without_asking_the_provider(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    result = runner.invoke(app, ["setup", "--minimal", "--no-verify"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        "✓ anthropic stored without checking it (--no-verify) in the OS keychain "
        f"(service vante, account {ACCOUNT})"
    ) in lines(result.output)
    assert provider.requests == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_the_entered_key_is_redacted_from_the_rest_of_the_run(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    from vante.redaction import process_redactor

    result = runner.invoke(app, ["setup", "--minimal", "--no-verify"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert process_redactor().redact_text(f"echo {KEY}") == f"echo [REDACTED:{ACCOUNT}]"


def test_without_a_keychain_setup_explains_the_variable_and_writes_the_key_nowhere(
    containers: FakeContainerCli, provider: FakeProvider, global_config: Path, tmp_path: Path
) -> None:
    keyring.set_keyring(fail.Keyring())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ anthropic no usable OS keychain here, so setup stored the key nowhere; set "
        "VANTE_PROVIDERS__ANTHROPIC__API_KEY in your environment instead, for example in your "
        "shell profile"
    ) in lines(result.output)
    assert "API key" not in result.output
    assert provider.requests == []
    assert not any(KEY in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_a_key_in_the_vante_variable_counts_as_configured(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__ANTHROPIC__API_KEY", KEY)

    result = runner.invoke(app, ["setup", "--minimal"], input="")

    assert result.exit_code == 0, result.output
    assert "✓ anthropic a key is configured, from VANTE_PROVIDERS__ANTHROPIC__API_KEY" in lines(
        result.output
    )
    assert KEY not in result.output
    assert keyring.get_password("vante", ACCOUNT) is None


def test_setup_warns_that_anthropic_api_key_is_ignored(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-someone-elses-key")

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        "! ANTHROPIC_API_KEY is set, but vante ignores it: vante's Anthropic key comes only from "
        "VANTE_PROVIDERS__ANTHROPIC__API_KEY, the global config or the OS keychain"
    ) in lines(result.output)
    assert provider.api_keys() == [KEY]
    assert "sk-ant-someone-elses-key" not in result.output


def test_setup_adds_only_the_missing_models_and_keeps_the_rest_of_the_global_config(
    containers: FakeContainerCli, provider: FakeProvider, global_config: Path
) -> None:
    global_config.parent.mkdir(parents=True)
    original = (
        "# my settings\n"
        "[models]\n"
        'lead = "anthropic:claude-opus-5-5"  # the big one\n'
        "\n"
        "[dns]\n"
        'resolver = "https://dns.example/dns-query"\n'
    )
    global_config.write_text(original)

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert f"✓ models wrote the defaults for specialist and report to {global_config}" in lines(
        result.output
    )
    text = global_config.read_text()
    assert text.startswith(
        '# my settings\n[models]\nlead = "anthropic:claude-opus-5-5"  # the big one\n'
    )
    assert tomllib.loads(text) == {
        "models": {
            "lead": "anthropic:claude-opus-5-5",
            "specialist": "anthropic:claude-haiku-5-5",
            "report": "anthropic:claude-sonnet-5-5",
        },
        "dns": {"resolver": "https://dns.example/dns-query"},
    }
    assert b"claude-opus-5-5" in provider.requests[0].read()


@pytest.fixture
def interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "interactive", lambda: True)


@pytest.mark.usefixtures("interactive")
def test_init_offers_setup_when_no_key_resolves_and_then_creates_the_project(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input=f"y\ny\n{KEY}\n")

    assert result.exit_code == 0, result.output
    assert "No LLM provider key is configured. Run `vante setup` first? [Y/n]: y" in result.output
    assert "vante is ready." in result.output
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_setup_is_declined(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="n\n")

    assert result.exit_code == 0, result.output
    assert "vante is ready." not in result.output
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_doesnt_offer_setup_when_a_key_resolves(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    keyring.set_password("vante", ACCOUNT, KEY)

    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert "vante setup" not in result.output
    assert (tmp_path / "case" / "vante.db").is_file()


def test_init_without_a_terminal_only_hints_at_setup(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert "No LLM provider key is configured; run `vante setup` before you open a session." in (
        result.output
    )
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


def test_the_size_shown_is_for_the_platform_extra_args_pulls_for(
    containers: FakeContainerCli,
    provider: FakeProvider,
    tmp_path: Path,
    global_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("vante.adapters.images.platform.machine", lambda: "x86_64")
    lock = tmp_path / "images.lock"
    lock.write_text(lock.read_text().replace("arm64 = 45_600_000", "arm64 = 40_100_000"))
    global_config.parent.mkdir(parents=True)
    global_config.write_text('[container]\nextra_args = ["--platform", "linux/arm64"]\n')

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n")

    assert result.exit_code == 0, result.output
    assert "subfinder 40.1 MB" in lines(result.output)
    assert containers.pull_platforms == ["linux/arm64", "linux/arm64"]
