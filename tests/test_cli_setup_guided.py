"""`vante setup` without a lead model: it asks for one provider and its model (ADR-0028).

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

import tomllib
from pathlib import Path

import keyring
import pytest
from cli_support import ACCOUNT, KEY, lines, runner
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from keyring.backends import fail
from setup_support import CONNECTED, MODELS

from vante.cli import app

pytestmark = pytest.mark.usefixtures("setup_environment")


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
