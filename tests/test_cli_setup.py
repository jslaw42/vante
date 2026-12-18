"""`vante setup`: a fresh machine to ready in one step, as the analyst runs it (ADR-0025).

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

import logging
import os
import re
import tomllib
from pathlib import Path
from typing import Any, override

import httpx
import keyring
import pytest
import typer
from fake_containers import FakeContainerCli
from fake_provider import FakeProvider
from fake_proxy import FakeProxy, Tunnel
from keyring.backend import KeyringBackend
from keyring.backends import chainer, fail
from keyring.compat import properties
from keyring.errors import PasswordSetError
from typer.testing import CliRunner

from vante import cli, llm
from vante.adapters.images import ImagesLockError
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import Registry, load_registry
from vante.cli import app
from vante.config import Config, ConfigError, ModelRole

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
    assert (
        "No Anthropic API key is configured, so sessions can't start; run `vante setup` to store "
        "one in the OS keychain, or set VANTE_PROVIDERS__ANTHROPIC__API_KEY"
    ) in lines(result.output)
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


def test_the_yes_help_says_the_key_prompt_reads_the_terminal_and_how_to_script_the_key() -> None:
    result = runner.invoke(app, ["setup", "--help"])

    assert result.exit_code == 0, result.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    shown = " ".join(" ".join(line.strip("│ ") for line in plain.splitlines()).split())
    assert "standard input" not in shown
    assert (
        "Answer yes to every question, for scripts. It still asks at the terminal for a key "
        "that isn't configured; to give a script the key, set it in VANTE_PROVIDERS__<PROVIDER>"
        "__API_KEY instead." in shown
    ), shown


@pytest.mark.usefixtures("interactive")
def test_init_in_an_existing_project_fails_before_offering_setup(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    keyring.set_password("vante", ACCOUNT, KEY)
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    keyring.get_keyring().delete_password("vante", ACCOUNT)

    result = runner.invoke(app, ["init", "case"], input="y\ny\n")

    assert result.exit_code == 1, result.output
    assert "already holds a project: vante.toml exists" in result.output
    assert "vante setup" not in result.output
    assert containers.log == []


@pytest.mark.usefixtures("interactive")
@pytest.mark.parametrize(
    ("error", "shown_as"),
    [
        (
            ManifestError("adapters/subfinder/manifest.toml: timeout must be positive"),
            "error: adapters/subfinder/manifest.toml: timeout must be positive",
        ),
        (
            ImagesLockError("images.lock: [images] subfinder has no digest"),
            "error: images.lock: [images] subfinder has no digest",
        ),
        (
            ConfigError("config.toml: container.cli: String should have at least 1 character"),
            "error: config.toml: container.cli: String should have at least 1 character",
        ),
        (
            PermissionError(13, "Permission denied", "/opt/vante/adapters"),
            "error: [Errno 13] Permission denied: '/opt/vante/adapters'",
        ),
        (
            RuntimeError("the keychain's helper crashed"),
            "error: RuntimeError: the keychain's helper crashed",
        ),
    ],
    ids=["manifest", "images-lock", "config", "os", "anything-else"],
)
def test_init_creates_the_project_when_setup_fails_with_an_error(
    containers: FakeContainerCli,
    provider: FakeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    shown_as: str,
) -> None:
    def broken() -> Registry:
        raise error

    monkeypatch.setattr(cli, "adapter_registry", broken)

    result = runner.invoke(app, ["init", "case"], input="y\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert shown_as in shown
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in shown
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_the_keychain_fails_while_looking_for_a_key(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    class CrashingKeychain(FileKeyring):
        priority = 5

        @override
        def get_password(self, service: str, username: str) -> str | None:
            raise RuntimeError("the keychain's helper crashed")

    keyring.set_keyring(CrashingKeychain())

    result = runner.invoke(app, ["init", "case"], input="y\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "error: RuntimeError: the keychain's helper crashed" in shown
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in shown
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_input_ends_at_the_setup_question(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="")  # Ctrl-D

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_the_setup_question_is_interrupted_with_ctrl_c(
    containers: FakeContainerCli,
    provider: FakeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(typer, "confirm", interrupted)

    result = runner.invoke(app, ["init", "case"])

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_the_key_prompt_is_ended_with_ctrl_d(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="y\ny\n")  # then end of input

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert keyring.get_password("vante", ACCOUNT) is None
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_setup_is_interrupted_with_ctrl_c(
    containers: FakeContainerCli,
    provider: FakeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def interrupted(reference: str, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(containers, "pull", interrupted)

    result = runner.invoke(app, ["init", "case"], input="y\ny\n")

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert (tmp_path / "case" / "vante.db").is_file()


class FileKeyring(KeyringBackend):
    """A plaintext file keyring, like `keyrings.alt`'s, which keyring ranks below 1."""

    priority = 0.5

    def __init__(self) -> None:
        self.passwords: dict[tuple[str, str], str] = {}

    @override
    def get_password(self, service: str, username: str) -> str | None:
        return self.passwords.get((service, username))

    @override
    def set_password(self, service: str, username: str, password: str) -> None:
        self.passwords[(service, username)] = password

    @override
    def delete_password(self, service: str, username: str) -> None:
        self.passwords.pop((service, username), None)


NO_KEYCHAIN = (
    "✗ anthropic no usable OS keychain here, so setup stored the key nowhere; set "
    "VANTE_PROVIDERS__ANTHROPIC__API_KEY in your environment instead, for example in your "
    "shell profile"
)


def test_a_chain_of_file_keyrings_is_not_a_usable_keychain(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [FileKeyring(), FileKeyring()]
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: files)
    keyring.set_keyring(chainer.ChainerBackend())
    assert keyring.get_keyring().priority == 10

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert NO_KEYCHAIN in lines(result.output)
    assert [file.passwords for file in files] == [{}, {}]


class SecretServiceWithoutDBus(FileKeyring):
    """SecretService forced on a host without D-Bus: asking its priority raises, as keyring's
    own backend does."""

    @override
    @properties.classproperty
    def priority(cls) -> float:
        raise RuntimeError(
            "The Secret Service daemon is neither running nor activatable through D-Bus"
        )


def test_a_keychain_that_cant_start_gives_the_variable_advice_not_a_traceback(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    backend = SecretServiceWithoutDBus()
    keyring.set_keyring(backend)

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert NO_KEYCHAIN in lines(result.output)
    assert backend.passwords == {}


CHAINED_FILE_KEYRING = (
    "✗ anthropic your keyring chains a file keyring, such as one from keyrings.alt, that "
    "could write the key to disk, so setup stored the key nowhere; set "
    "PYTHON_KEYRING_BACKEND to your OS keychain's backend, or set "
    "VANTE_PROVIDERS__ANTHROPIC__API_KEY in your environment instead"
)


def test_a_keychain_chained_with_a_file_keyring_is_refused_and_says_how_to_fix_it(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OsKeychain(FileKeyring):
        priority = 5

    keychain, file = OsKeychain(), FileKeyring()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [keychain, file])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert CHAINED_FILE_KEYRING in lines(result.output)
    assert keychain.passwords == {}
    assert file.passwords == {}


def test_a_chain_of_real_keychains_stores_the_key_in_the_first(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OsKeychain(FileKeyring):
        priority = 5

    class OtherKeychain(FileKeyring):
        priority = 1

    keychain, other = OsKeychain(), OtherKeychain()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [other, keychain])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert keychain.passwords == {("vante", ACCOUNT): KEY}
    assert other.passwords == {}


def test_a_chain_that_could_fall_through_to_a_file_keyring_is_not_a_usable_keychain(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ReadOnlyKeychain(FileKeyring):
        """A keychain that only reads, so the chainer moves on to the next backend."""

        priority = 5

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise NotImplementedError

    file = FileKeyring()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [file, ReadOnlyKeychain()])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert CHAINED_FILE_KEYRING in lines(result.output)
    assert file.passwords == {}


def test_a_keychain_that_refuses_to_store_the_key_gives_the_variable_advice(
    containers: FakeContainerCli, provider: FakeProvider, tmp_path: Path
) -> None:
    class LockedKeychain(FileKeyring):
        priority = 5

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise PasswordSetError("Can't store password on keychain: (-25308, 'Unknown Error')")

    keyring.set_keyring(LockedKeychain())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert NO_KEYCHAIN in lines(result.output)
    assert provider.api_keys() == [KEY]
    assert KEY not in result.output
    assert not any(KEY in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_a_proxy_variable_under_direct_llm_egress_stops_the_key_being_stored(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:3128")

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ anthropic not stored: HTTPS_PROXY is set, but the egress is direct: the run would "
        "bypass that proxy and expose your address. Unset it, or define an egress profile for "
        "the proxy and select it."
    ) in lines(result.output)
    assert provider.requests == []
    assert keyring.get_password("vante", ACCOUNT) is None


def test_setup_warns_that_anthropic_proxy_is_ignored(
    containers: FakeContainerCli, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_PROXY", "http://proxy.corp.example:3128")

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        "! ANTHROPIC_PROXY is set, but vante ignores it: vante's Anthropic calls go out through "
        "the egress profile llm.egress names in the global config"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        (429, "Number of request tokens has exceeded your per-minute rate limit"),
        (529, "Overloaded"),
    ],
)
def test_a_provider_answer_that_doesnt_judge_the_key_points_at_no_verify(
    containers: FakeContainerCli, provider: FakeProvider, status: int, answer: str
) -> None:
    provider.status = status

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    [shown] = [line for line in lines(result.output) if line.startswith("✗ anthropic")]
    assert shown.startswith(f"✗ anthropic not stored: the provider answered with HTTP {status}: ")
    assert answer in shown
    assert shown.endswith(
        "; run `vante setup` again later, or `vante setup --no-verify` to store the key without "
        "checking it"
    ), shown
    assert keyring.get_password("vante", ACCOUNT) is None


def test_a_model_the_provider_doesnt_know_points_at_the_models_in_the_global_config(
    containers: FakeContainerCli, provider: FakeProvider
) -> None:
    provider.status = 404

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ anthropic not stored: the provider doesn't know the model "
        "anthropic:claude-sonnet-5-5; set a model it knows in the [models] setting"
    ) in lines(result.output)
    assert "--no-verify" not in result.output
    assert keyring.get_password("vante", ACCOUNT) is None
