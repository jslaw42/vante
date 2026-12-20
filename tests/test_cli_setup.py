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

import keyring
import pytest
import typer
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from fake_proxy import FakeProxy, Tunnel
from keyring.backend import KeyringBackend
from keyring.backends import chainer, fail
from keyring.compat import properties
from keyring.errors import PasswordSetError
from typer.testing import CliRunner

from vante import cli, llm_transport
from vante.adapters.images import ImagesLockError
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import Registry, load_registry
from vante.cli import app
from vante.config import ConfigError

runner = CliRunner()

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "1" * 64
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
KEY = "sk-gw-fake-key-for-tests-0123456789"
LABEL = "providers.gateway.api_key"
ACCOUNT = f"{LABEL}@https://gateway.example/v1"
GLOBAL = (
    '[providers.gateway]\nbase_url = "https://gateway.example/v1"\n'
    '[models]\nlead = "gateway:big-model"\n'
)
CONNECTED = (
    "✓ gateway https://gateway.example/v1/models answered HTTP 200: the endpoint is reachable "
    "over HTTP; that doesn't show that a model is available or supports tool calling"
)
MODELS = "✓ models lead gateway:big-model, specialist gateway:big-model, report gateway:big-model"


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or `VANTE_*` variables, a registry with sizes, a wide table."""
    for name in list(os.environ):
        if name.startswith(("VANTE_", "OPENAI_", "AZURE_OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    config_toml = tmp_path / "xdg" / "vante" / "config.toml"
    config_toml.parent.mkdir(parents=True)
    config_toml.write_text(GLOBAL)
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
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeEndpoint:
    fake = FakeEndpoint()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def global_config(tmp_path: Path) -> Path:
    return tmp_path / "xdg" / "vante" / "config.toml"


def lines(output: str) -> list[str]:
    return [" ".join(line.split()) for line in output.splitlines()]


def test_setup_checks_the_runtime_pulls_images_and_stores_a_key_it_was_asked_to_check(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    global_config: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\ny\n")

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
        f"✓ gateway key stored in the OS keychain (service vante, account {ACCOUNT})",
        "Models",
        MODELS,
        "Connection check",
        CONNECTED,
        "vante is ready.",
    ):
        assert line in shown, line
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert [(r.method, str(r.url)) for r in provider.requests] == [
        ("GET", "https://gateway.example/v1/models")
    ]
    assert global_config.read_text() == GLOBAL
    assert KEY not in result.output
    assert KEY not in caplog.text


def test_a_second_run_shows_what_is_done_and_asks_nothing(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    assert runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n").exit_code == 0
    written = global_config.read_text()
    containers.pulls.clear()
    provider.requests.clear()

    result = runner.invoke(app, ["setup"], input="")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        "✓ images all 2 pinned images are pulled",
        "✓ gateway https://gateway.example/v1, remote, through the egress profile direct; key "
        f"from the OS keychain (service vante, account {ACCOUNT})",
        MODELS,
        "vante is ready.",
    ):
        assert line in shown, line
    assert "?" not in result.output
    assert containers.pulls == []
    assert provider.requests == []
    assert global_config.read_text() == written


def test_minimal_skips_the_images_but_still_checks_the_runtime_and_stores_the_key(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "✓ docker found; the daemon answers (OrbStack, version 29.8.2)" in shown
    assert "- images skipped (--minimal); `vante tools pull` pulls them when you want them" in shown
    assert containers.pulls == []
    assert containers.inspected == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_yes_pulls_without_asking_but_still_asks_for_the_key(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup", "--yes"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert "Pull them now? [Y/n]: y (--yes)" in result.output
    assert "never a prompt. [y/N]: n (--yes)" in result.output
    assert provider.requests == []
    assert containers.pulls == [FORWARDER, SUBFINDER]
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_declining_the_pull_leaves_the_images_for_later(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup"], input=f"n\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert "! images not pulled; `vante tools pull` pulls them when you want them" in lines(
        result.output
    )
    assert containers.pulls == []


def test_an_image_without_a_recorded_size_is_shown_as_size_unknown(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text(lock.read_text().split("\n[sizes.subfinder]")[0])

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "subfinder size unknown" in shown
    assert "2 images to pull, 12.3 MB to download plus subfinder, whose size is unknown" in shown


def test_a_failed_pull_says_so_and_exits_1(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    containers.pull_errors = {SUBFINDER: "manifest unknown"}

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert (
        "✗ images couldn't pull subfinder: manifest unknown; run `vante tools pull` to try again"
        in shown
    )
    assert "Setup isn't finished; see what failed above." in shown


def test_pull_progress_and_errors_are_shown_redacted(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "fixture-pull-secret-11"  # noqa: S105 -- a fake key
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    containers.pull_output = [f"auth to registry as {secret}"]
    containers.pull_errors = {SUBFINDER: f"denied for {secret}"}

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert secret not in result.output
    shown = lines(result.output)
    assert "auth to registry as [REDACTED:keys.demo]" in shown
    assert "✗ images couldn't pull subfinder: denied for [REDACTED:keys.demo]; run " in (
        result.output
    )


def test_without_a_usable_runtime_setup_gives_doctors_advice_and_exits_1(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    containers.not_installed = True

    result = runner.invoke(app, ["setup"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert (
        "✗ docker the container CLI 'docker' isn't installed or isn't on PATH; "
        "install Docker, OrbStack, Colima or Podman, or set container.cli"
    ) in shown
    assert "- images not pulled: no usable container runtime" in shown
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_a_key_the_provider_refuses_is_not_stored(
    containers: FakeContainerCli, provider: FakeEndpoint, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    provider.models_status = 401

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert "Keep the key anyway? [y/N]:" in result.output
    shown = lines(result.output)
    assert (
        "✗ gateway key not stored: the endpoint refused it; run `vante setup` again to enter "
        "another"
    ) in shown
    assert (
        "✗ gateway https://gateway.example/v1/models refused the credentials with HTTP 401"
    ) in shown
    assert keyring.get_password("vante", ACCOUNT) is None
    assert KEY not in result.output
    assert KEY not in caplog.text


def test_a_key_the_provider_refuses_can_be_kept_anyway(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    provider.models_status = 401

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\ny\n")

    assert result.exit_code == 1, result.output
    assert (
        "! gateway key stored in the OS keychain (service vante, account "
        f"{ACCOUNT}) although the endpoint refused it"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert KEY not in result.output


@pytest.fixture
def llm_proxy(monkeypatch: pytest.MonkeyPatch, global_config: Path) -> FakeProxy:
    """A SOCKS proxy `llm.egress` names, which every LLM client vante builds connects to.

    The probe stays real: key resolution, the reachability check and the proxied transport all
    run, only the network under them is this fake.
    """
    global_config.write_text(
        GLOBAL + '[llm]\negress = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n'
    )
    proxy = FakeProxy(FakeEndpoint().handle, protocol="socks5")
    monkeypatch.setattr(llm_transport, "test_network", proxy.sync_backend)
    return proxy


def test_the_connection_check_goes_through_the_llm_egress_proxy(
    containers: FakeContainerCli, llm_proxy: FakeProxy
) -> None:
    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert CONNECTED in lines(result.output)
    assert set(llm_proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert llm_proxy.tunnels == [Tunnel(host="gateway.example", port=443, by_name=True)]
    assert llm_proxy.credentials == [("analyst", "pr0xy-pa55")]
    assert [(r.url.host, r.url.path) for r in llm_proxy.requests] == [
        ("gateway.example", "/v1/models")
    ]
    assert llm_proxy.requests[0].headers["authorization"] == f"Bearer {KEY}"
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_the_connection_check_fails_closed_when_the_llm_egress_proxy_is_down_but_saves(
    containers: FakeContainerCli, llm_proxy: FakeProxy
) -> None:
    llm_proxy.reachable = False

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    shown = lines(result.output)
    assert any(
        line.startswith("✗ gateway the egress profile tor can't reach its proxy")
        and line.endswith("refused rather than sent direct; setup saved the settings anyway")
        for line in shown
    ), shown
    assert llm_proxy.tcp_connects == [("127.0.0.1", 9050)]
    assert llm_proxy.requests == []
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert KEY not in result.output
    assert "pr0xy-pa55" not in result.output


def test_the_connection_check_names_the_llm_egress_when_the_proxy_drops_after_the_check(
    containers: FakeContainerCli, llm_proxy: FakeProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = llm_proxy.sync_backend()
    real_connect = network.connect_tcp

    def then_the_proxy_drops(*args: Any, **kwargs: Any) -> Any:
        stream = real_connect(*args, **kwargs)
        llm_proxy.reachable = False  # after the reachability check
        return stream

    monkeypatch.setattr(network, "connect_tcp", then_the_proxy_drops)
    monkeypatch.setattr(llm_transport, "test_network", lambda: network)

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    # An endpoint that can't be reached yet doesn't stop setup saving its settings.
    assert result.exit_code == 0, result.output
    [shown] = [line for line in lines(result.output) if line.startswith("! gateway")]
    assert shown.startswith(
        "! gateway couldn't reach https://gateway.example/v1/models through the egress profile "
        "tor: "
    ), shown
    assert shown.endswith(
        "; setup saved the settings anyway; run `vante doctor --test-llm` once the endpoint is up"
    ), shown
    assert set(llm_proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert llm_proxy.requests == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_without_opting_in_setup_stores_the_key_and_sends_nothing(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert (
        "Check the connection now? Setup sends each provider one GET of its models list, never "
        "a prompt. [y/N]:"
    ) in result.output
    stored = f"✓ gateway key stored in the OS keychain (service vante, account {ACCOUNT})"
    assert stored in lines(result.output)
    assert "Connection check" not in result.output
    assert provider.requests == []
    assert provider.connects == []
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_the_entered_key_is_redacted_from_the_rest_of_the_run(
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    from vante.redaction import process_redactor

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert process_redactor().redact_text(f"echo {KEY}") == f"echo [REDACTED:{LABEL}]"


def test_without_a_keychain_setup_explains_the_variable_and_writes_the_key_nowhere(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path, tmp_path: Path
) -> None:
    keyring.set_keyring(fail.Keyring())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ gateway no usable OS keychain here, so setup stored the key nowhere; set "
        "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead, for example in your "
        "shell profile"
    ) in lines(result.output)
    assert "API key" not in result.output
    assert provider.requests == []
    assert not any(KEY in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_a_key_in_the_vante_variable_counts_as_configured(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", KEY)

    result = runner.invoke(app, ["setup", "--minimal"], input="")

    assert result.exit_code == 0, result.output
    assert (
        "✓ gateway https://gateway.example/v1, remote, through the egress profile direct; key "
        "from VANTE_PROVIDERS__GATEWAY__API_KEY"
    ) in lines(result.output)
    assert KEY not in result.output
    assert keyring.get_password("vante", ACCOUNT) is None


def test_setup_warns_that_openai_api_key_is_ignored(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-someone-elses-key")

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        "! OPENAI_API_KEY is set, but vante ignores it: a provider's key comes only from "
        "VANTE_PROVIDERS__<NAME>__API_KEY, the global config or the OS keychain"
    ) in lines(result.output)
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert "sk-someone-elses-key" not in result.output


def test_without_a_lead_model_setup_walks_through_one_provider_and_its_model(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text('# mine\n[dns]\nresolver = "https://dns.example/dns-query"\n')
    answers = ["gateway", "https://Gateway.example/v1/", "y", KEY, "big-model", "y"]

    result = runner.invoke(app, ["setup", "--minimal"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        f"✓ config saved provider gateway and lead model gateway:big-model to {global_config}",
        f"✓ gateway key stored in the OS keychain (service vante, account {ACCOUNT})",
        MODELS,
        "Connection check",
        CONNECTED,
        "vante is ready.",
    ):
        assert line in shown, line
    written = global_config.read_text()
    assert written.startswith('# mine\n[dns]\nresolver = "https://dns.example/dns-query"\n')
    assert tomllib.loads(written) == {
        "dns": {"resolver": "https://dns.example/dns-query"},
        "providers": {"gateway": {"base_url": "https://gateway.example/v1"}},
        "models": {"lead": "gateway:big-model"},
    }
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert [(r.method, str(r.url)) for r in provider.requests] == [
        ("GET", "https://gateway.example/v1/models")
    ]
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert KEY not in result.output


def test_a_local_server_needs_no_key_by_default_and_setup_sends_it_no_authorization(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text("")
    answers = ["ollama", "http://localhost:11434/v1", "", "qwen3:32b", "y"]

    result = runner.invoke(app, ["setup", "--minimal"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    assert "Does http://localhost:11434/v1 need an API key? [y/N]:" in result.output
    assert "API key" not in result.output.replace("need an API key", "")
    assert tomllib.loads(global_config.read_text()) == {
        "providers": {"ollama": {"base_url": "http://localhost:11434/v1", "auth": False}},
        "models": {"lead": "ollama:qwen3:32b"},
    }
    shown = lines(result.output)
    assert (
        "✓ ollama http://localhost:11434/v1, on this machine, direct; without authentication"
    ) in shown
    assert [str(r.url) for r in provider.requests] == ["http://localhost:11434/v1/models"]
    assert provider.authorizations() == [None]


def test_setup_asks_again_for_a_name_or_url_it_cant_use(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text("")
    answers = [
        "Work-GW",
        "work_gw",
        "https://user:pa55@llm.example/v1",
        "http://10.0.0.5:8000/v1",
        "https://llm.example/inference/openai/v1",
        "n",
        "",
        "gpt 5",
        "openai/gpt-5",
        "",
    ]

    result = runner.invoke(app, ["setup", "--minimal"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    for line in (
        "A provider name starts with a lowercase letter and uses lowercase letters, digits and "
        "single underscores, for example work_gateway.",
        "The base URL must not carry credentials; give the provider's key as api_key, in "
        "VANTE_PROVIDERS__<NAME>__API_KEY or in the OS keychain.",
        "Plain http:// is allowed only to localhost or a loopback address; use https://, or "
        f"define the provider in {global_config} yourself with allow_insecure = true.",
        "A model ID can't be empty or contain spaces.",
    ):
        assert line in shown, line
    assert tomllib.loads(global_config.read_text()) == {
        "providers": {
            "work_gw": {"base_url": "https://llm.example/inference/openai/v1", "auth": False}
        },
        "models": {"lead": "work_gw:openai/gpt-5"},
    }
    assert "pa55" not in global_config.read_text()
    assert provider.requests == []


def test_setup_uses_a_provider_already_defined_and_only_asks_for_the_model(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    global_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_config.write_text("")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", KEY)

    result = runner.invoke(app, ["setup", "--minimal"], input="gateway\nbig-model\n\n")

    assert result.exit_code == 0, result.output
    assert (
        "Using the provider gateway (https://gateway.example/v1) from "
        "VANTE_PROVIDERS__GATEWAY__BASE_URL."
    ) in lines(result.output)
    assert tomllib.loads(global_config.read_text()) == {"models": {"lead": "gateway:big-model"}}
    assert keyring.get_password("vante", ACCOUNT) is None


def test_setup_saves_a_provider_whose_server_isnt_running_yet(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text("")
    provider.proxy.reachable = False
    answers = ["lmstudio", "http://127.0.0.1:1234/v1", "n", "qwen3-coder"]

    result = runner.invoke(
        app, ["setup", "--minimal", "--test-llm"], input="\n".join(answers) + "\n"
    )

    assert result.exit_code == 0, result.output
    [shown] = [line for line in lines(result.output) if line.startswith("! lmstudio")]
    assert shown.startswith("! lmstudio couldn't reach http://127.0.0.1:1234/v1/models")
    assert tomllib.loads(global_config.read_text())["models"] == {"lead": "lmstudio:qwen3-coder"}

    second = runner.invoke(app, ["setup", "--minimal"], input="")

    assert second.exit_code == 0, second.output
    assert "?" not in second.output


def test_a_new_provider_is_saved_even_when_it_refuses_the_key(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text("")
    provider.models_status = 403
    answers = ["gateway", "https://gateway.example/v1", "y", KEY, "big-model"]

    result = runner.invoke(
        app, ["setup", "--minimal", "--test-llm"], input="\n".join(answers) + "\n\n"
    )

    assert result.exit_code == 1, result.output
    assert tomllib.loads(global_config.read_text())["models"] == {"lead": "gateway:big-model"}
    assert keyring.get_password("vante", ACCOUNT) is None

    provider.models_status = 200
    again = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert again.exit_code == 0, again.output
    assert keyring.get_password("vante", ACCOUNT) == KEY


def test_guided_setup_without_a_keychain_saves_the_provider_and_explains_the_variable_once(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text("")
    keyring.set_keyring(fail.Keyring())
    answers = ["gateway", "https://gateway.example/v1", "y", "big-model", ""]

    result = runner.invoke(app, ["setup", "--minimal"], input="\n".join(answers) + "\n")

    assert result.exit_code == 1, result.output
    advice = (
        "✗ gateway no usable OS keychain here, so setup stored the key nowhere; set "
        "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead, for example in your "
        "shell profile"
    )
    assert lines(result.output).count(advice) == 1
    assert "API key for provider" not in result.output
    assert tomllib.loads(global_config.read_text()) == {
        "providers": {"gateway": {"base_url": "https://gateway.example/v1"}},
        "models": {"lead": "gateway:big-model"},
    }
    assert provider.requests == []


def test_guided_setup_asks_for_a_blank_key_only_once(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    global_config.write_text("")
    answers = ["gateway", "https://gateway.example/v1", "y", "   ", "big-model", ""]

    result = runner.invoke(app, ["setup", "--minimal"], input="\n".join(answers) + "\n")

    assert result.exit_code == 1, result.output
    assert result.output.count("API key for provider gateway") == 1
    assert "✗ gateway no key entered; run `vante setup` again to enter one" in lines(result.output)
    assert tomllib.loads(global_config.read_text())["models"] == {"lead": "gateway:big-model"}


def test_setup_refuses_to_rewrite_a_config_it_cant_extend_without_changing_it(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path
) -> None:
    original = 'providers = { other = { base_url = "https://other.example/v1" } }\n'
    global_config.write_text(original)
    answers = ["ollama", "http://localhost:11434/v1", "n", "qwen3:32b"]

    result = runner.invoke(app, ["setup", "--minimal"], input="\n".join(answers) + "\n")

    assert result.exit_code == 1, result.output
    assert (
        f"✗ config vante can't write to {global_config} without changing what else it says; "
        "add [providers.ollama] with base_url = 'http://localhost:11434/v1' and [models] lead "
        '= "ollama:qwen3:32b" yourself'
    ) in lines(result.output)
    assert global_config.read_text() == original


@pytest.fixture
def interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "interactive", lambda: True)


@pytest.mark.usefixtures("interactive")
def test_init_offers_setup_when_no_key_resolves_and_then_creates_the_project(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input=f"y\ny\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert "No LLM provider key is configured. Run `vante setup` first? [Y/n]: y" in result.output
    assert "vante is ready." in result.output
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_setup_is_declined(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="n\n")

    assert result.exit_code == 0, result.output
    assert "vante is ready." not in result.output
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_doesnt_offer_setup_when_a_key_resolves(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    keyring.set_password("vante", ACCOUNT, KEY)

    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert "vante setup" not in result.output
    assert (tmp_path / "case" / "vante.db").is_file()


def test_init_without_a_terminal_only_hints_at_setup(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert (
        "No API key is configured for the provider gateway, so sessions can't start; run "
        "`vante setup` to store one in the OS keychain, or set VANTE_PROVIDERS__GATEWAY__API_KEY"
    ) in lines(result.output)
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_offers_setup_when_no_lead_model_is_configured(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path, tmp_path: Path
) -> None:
    global_config.write_text("")
    answers = ["y", "n", "ollama", "http://localhost:11434/v1", "n", "qwen3:32b", "n"]

    result = runner.invoke(app, ["init", "case"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    assert "No lead model is configured. Run `vante setup` first? [Y/n]: y" in result.output
    assert "vante is ready." in result.output
    assert tomllib.loads(global_config.read_text())["models"] == {"lead": "ollama:qwen3:32b"}
    assert (tmp_path / "case" / "vante.db").is_file()


def test_init_without_a_terminal_or_a_lead_model_only_hints_at_setup(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path, tmp_path: Path
) -> None:
    global_config.write_text("")

    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert (
        "No lead model is configured, so sessions can't start; run `vante setup`, or set "
        f'[models] lead = "<provider>:<model>" in {global_config}'
    ) in lines(result.output)
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


def test_the_size_shown_is_for_the_platform_extra_args_pulls_for(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    tmp_path: Path,
    global_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("vante.adapters.images.platform.machine", lambda: "x86_64")
    lock = tmp_path / "images.lock"
    lock.write_text(lock.read_text().replace("arm64 = 45_600_000", "arm64 = 40_100_000"))
    global_config.write_text(GLOBAL + '[container]\nextra_args = ["--platform", "linux/arm64"]\n')

    result = runner.invoke(app, ["setup"], input=f"y\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert "subfinder 40.1 MB" in lines(result.output)
    assert containers.pull_platforms == ["linux/arm64", "linux/arm64"]


def test_the_yes_help_says_what_it_answers_and_how_to_script_the_rest() -> None:
    result = runner.invoke(app, ["setup", "--help"])

    assert result.exit_code == 0, result.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    shown = " ".join(" ".join(line.strip("│ ") for line in plain.splitlines()).split())
    assert "standard input" not in shown
    assert (
        "Give every yes-or-no question its default answer, for scripts; that never opts into "
        "the connection check. It still asks at the terminal for a provider, model or key that "
        "isn't configured; to script them, set VANTE_PROVIDERS__<ALIAS>__BASE_URL, "
        "VANTE_PROVIDERS__<ALIAS>__API_KEY and VANTE_MODELS__LEAD instead." in shown
    ), shown


@pytest.mark.usefixtures("interactive")
def test_init_in_an_existing_project_fails_before_offering_setup(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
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
    provider: FakeEndpoint,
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
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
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
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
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
    provider: FakeEndpoint,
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
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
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
    provider: FakeEndpoint,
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
    "✗ gateway no usable OS keychain here, so setup stored the key nowhere; set "
    "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead, for example in your "
    "shell profile"
)


def test_a_chain_of_file_keyrings_is_not_a_usable_keychain(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [FileKeyring(), FileKeyring()]
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: files)
    keyring.set_keyring(chainer.ChainerBackend())
    assert keyring.get_keyring().priority == 10

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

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
    containers: FakeContainerCli, provider: FakeEndpoint
) -> None:
    backend = SecretServiceWithoutDBus()
    keyring.set_keyring(backend)

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert NO_KEYCHAIN in lines(result.output)
    assert backend.passwords == {}


CHAINED_FILE_KEYRING = (
    "✗ gateway your keyring chains a file keyring, such as one from keyrings.alt, that "
    "could write the key to disk, so setup stored the key nowhere; set "
    "PYTHON_KEYRING_BACKEND to your OS keychain's backend, or set "
    "VANTE_PROVIDERS__GATEWAY__API_KEY in your environment instead"
)


def test_a_keychain_chained_with_a_file_keyring_is_refused_and_says_how_to_fix_it(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OsKeychain(FileKeyring):
        priority = 5

    keychain, file = OsKeychain(), FileKeyring()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [keychain, file])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert CHAINED_FILE_KEYRING in lines(result.output)
    assert keychain.passwords == {}
    assert file.passwords == {}


def test_a_chain_of_real_keychains_stores_the_key_in_the_first(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OsKeychain(FileKeyring):
        priority = 5

    class OtherKeychain(FileKeyring):
        priority = 1

    keychain, other = OsKeychain(), OtherKeychain()
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: [other, keychain])
    keyring.set_keyring(chainer.ChainerBackend())

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert keychain.passwords == {("vante", ACCOUNT): KEY}
    assert other.passwords == {}


def test_a_chain_that_could_fall_through_to_a_file_keyring_is_not_a_usable_keychain(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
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

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 1, result.output
    assert CHAINED_FILE_KEYRING in lines(result.output)
    assert file.passwords == {}


def test_a_keychain_that_refuses_to_store_the_key_gives_the_variable_advice(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    class LockedKeychain(FileKeyring):
        priority = 5

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise PasswordSetError("Can't store password on keychain: (-25308, 'Unknown Error')")

    keyring.set_keyring(LockedKeychain())

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert NO_KEYCHAIN in lines(result.output)
    assert provider.authorizations() == [f"Bearer {KEY}"]
    assert KEY not in result.output
    assert not any(KEY in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


def test_a_proxy_variable_under_direct_llm_egress_stops_the_connection_check(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:3128")

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 1, result.output
    assert (
        "✗ gateway HTTPS_PROXY is set, but the egress is direct: the run would bypass that "
        "proxy and expose your address. Unset it, or define an egress profile for the proxy "
        "and select it.; setup saved the settings anyway"
    ) in lines(result.output)
    assert provider.requests == []
    assert provider.connects == []


def test_setup_warns_that_openai_proxy_is_ignored(
    containers: FakeContainerCli, provider: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_PROXY", "http://proxy.corp.example:3128")

    result = runner.invoke(app, ["setup", "--minimal"], input=f"{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert (
        "! OPENAI_PROXY is set, but vante ignores it: LLM calls to a remote provider go out "
        "through the egress profile llm.egress names in the global config"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY


@pytest.mark.parametrize("status", [404, 429, 500])
def test_an_answer_that_doesnt_judge_the_key_warns_and_stores_it(
    containers: FakeContainerCli, provider: FakeEndpoint, status: int
) -> None:
    provider.models_status = status

    result = runner.invoke(app, ["setup", "--minimal", "--test-llm"], input=f"{KEY}\n")

    assert result.exit_code == 0, result.output
    assert (
        f"! gateway https://gateway.example/v1/models answered HTTP {status}; it may not offer "
        "a models list, which says nothing about inference"
    ) in lines(result.output)
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert provider.chat_requests() == []
