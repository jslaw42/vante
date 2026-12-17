"""The LLM provider seam: per-role models, key precedence, pinned SDK env, test hook (ADR-0025)."""

import os
from pathlib import Path
from typing import override

import httpx2
import keyring
import keyring.errors
import pytest
from conftest import MemoryKeyring
from keyring.backend import KeyringBackend
from langchain_anthropic import ChatAnthropic

from vante import llm
from vante.config import Config, ModelRole, load_config
from vante.llm import ANTHROPIC_BASE_URL, KEYRING_SERVICE, LlmError, chat_model


class _UnavailableKeyring(KeyringBackend):
    """Simulates headless Linux without a Secret Service."""

    priority = 1

    @override
    def get_password(self, service: str, username: str) -> str | None:
        raise keyring.errors.NoKeyringError("no backend")

    @override
    def set_password(self, service: str, username: str, password: str) -> None:
        raise keyring.errors.NoKeyringError("no backend")


def _config_with_key(
    tmp_path: Path, *, global_key: str | None = None, env_key: str | None = None
) -> Config:
    xdg = tmp_path / "xdg"
    if global_key is not None:
        config_toml = xdg / "vante" / "config.toml"
        config_toml.parent.mkdir(parents=True, exist_ok=True)
        config_toml.write_text(f'[providers.anthropic]\napi_key = "{global_key}"\n')
    env = {"XDG_CONFIG_HOME": str(xdg)}
    if env_key is not None:
        env["VANTE_PROVIDERS__ANTHROPIC__API_KEY"] = env_key
    return load_config(env=env)


def _ok_anthropic_response(req: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 2},
        },
    )


def test_chat_model_selects_the_configured_model_for_each_role_and_supports_override(
    tmp_path: Path,
) -> None:
    config = _config_with_key(tmp_path, env_key="sk-vante-key")

    lead = chat_model("lead", config)
    specialist = chat_model(ModelRole.SPECIALIST, config)
    report = chat_model("report", config)
    overridden = chat_model("specialist", config, model="anthropic:claude-opus-5-5")

    assert isinstance(lead, ChatAnthropic)
    assert isinstance(specialist, ChatAnthropic)
    assert isinstance(report, ChatAnthropic)
    assert isinstance(overridden, ChatAnthropic)
    assert lead.model == "claude-sonnet-5-5"
    assert specialist.model == "claude-haiku-5-5"
    assert report.model == "claude-sonnet-5-5"
    assert overridden.model == "claude-opus-5-5"


def test_key_precedence_is_env_over_global_over_keychain(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    fake_keyring.set_password(KEYRING_SERVICE, "providers.anthropic.api_key", "sk-from-keychain")

    from_keychain = chat_model("lead", _config_with_key(tmp_path))
    assert isinstance(from_keychain, ChatAnthropic)
    assert from_keychain._client.api_key == "sk-from-keychain"

    from_global = chat_model("lead", _config_with_key(tmp_path, global_key="sk-from-global"))
    assert isinstance(from_global, ChatAnthropic)
    assert from_global._client.api_key == "sk-from-global"

    from_env = chat_model(
        "lead", _config_with_key(tmp_path, global_key="sk-from-global", env_key="sk-from-env")
    )
    assert isinstance(from_env, ChatAnthropic)
    assert from_env._client.api_key == "sk-from-env"


def test_missing_key_fails_with_setup_hint_and_ignores_anthropic_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-foreign-key-never-use")
    config = _config_with_key(tmp_path)

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config)

    message = str(excinfo.value)
    assert "vante setup" in message
    assert "VANTE_PROVIDERS__ANTHROPIC__API_KEY" in message
    assert "ANTHROPIC_API_KEY" in message
    assert "sk-foreign-key-never-use" not in message


def test_unavailable_keyring_falls_through_to_missing_key_error(tmp_path: Path) -> None:
    original = keyring.get_keyring()
    keyring.set_keyring(_UnavailableKeyring())
    try:
        with pytest.raises(LlmError, match="vante setup"):
            chat_model("lead", _config_with_key(tmp_path))
    finally:
        keyring.set_keyring(original)


async def test_provider_and_proxy_environment_variables_have_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile_env = {
        "ANTHROPIC_API_KEY": "sk-env-evil",
        "ANTHROPIC_AUTH_TOKEN": "tok-env-evil",
        "ANTHROPIC_BASE_URL": "https://evil-base.example",
        "ANTHROPIC_API_URL": "https://evil-api.example",
        "ANTHROPIC_PROXY": "http://evil-anthropic-proxy.example:8080",
        "HTTP_PROXY": "http://evil-http-proxy.example:8080",
        "HTTPS_PROXY": "http://evil-https-proxy.example:8080",
        "ALL_PROXY": "socks5://evil-all-proxy.example:1080",
        "ANTHROPIC_CUSTOM_HEADERS": "X-Injected: bad\nAuthorization: Bearer evil-header",
        "ANTHROPIC_OPEN_TELEMETRY": "true",
        "ANTHROPIC_OPEN_TELEMETRY_PROPAGATION": "true",
        "ANTHROPIC_WEBHOOK_SIGNING_KEY": "whsec-evil",
        "LANGCHAIN_ANTHROPIC_STREAM_CHUNK_TIMEOUT_S": "1.5",
        "LANGSMITH_GATEWAY": "https://evil-gateway.example",
        "LANGSMITH_GATEWAY_API_KEY": "ls-gw-evil",
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "lsv2_pt_evil",
    }
    for name, value in hostile_env.items():
        monkeypatch.setenv(name, value)

    config = _config_with_key(tmp_path, env_key="sk-vante-own-key")
    model = chat_model("lead", config)
    assert isinstance(model, ChatAnthropic)

    # Tracing was forced off, while provider env vars were left intact for doctor/setup to warn on.
    assert os.environ["LANGSMITH_TRACING"] == "false"
    assert "LANGSMITH_API_KEY" not in os.environ
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-env-evil"

    # Both sync and async clients are pinned.
    for client in (model._client, model._async_client):
        assert str(client.base_url).rstrip("/") == ANTHROPIC_BASE_URL
        assert client.api_key == "sk-vante-own-key"
        assert client.auth_token is None
        assert client.timeout is not None
        assert client.webhook_key == ""
        assert client.open_telemetry["propagation"] is False
        assert client.open_telemetry["traces"]["enabled"] is False
        assert client._client._mounts == {}
    assert model.stream_chunk_timeout == 120.0

    # Prove on actual wire requests (sync and async) that every hostile env var had zero effect.
    seen: list[httpx2.Request] = []

    def record(req: httpx2.Request) -> httpx2.Response:
        seen.append(req)
        return _ok_anthropic_response(req)

    transport = httpx2.MockTransport(record)
    model._client._client._transport = transport
    model._async_client._client._transport = transport

    sync_reply = model.invoke("ping sync")
    async_reply = await model.ainvoke("ping async")

    assert sync_reply.content == "ok"
    assert async_reply.content == "ok"
    assert len(seen) == 2
    for req in seen:
        assert str(req.url) == f"{ANTHROPIC_BASE_URL}/v1/messages"
        assert req.headers["authorization"] == "Bearer sk-vante-own-key"
        assert "x-injected" not in req.headers
        raw_headers = str(req.headers).lower()
        assert "evil" not in raw_headers


def test_invalid_role_and_invalid_model_override_raise_llm_error(tmp_path: Path) -> None:
    config = _config_with_key(tmp_path, env_key="sk-vante-key")

    with pytest.raises(LlmError, match="scout"):
        chat_model("scout", config)

    with pytest.raises(LlmError, match="openai"):
        chat_model("lead", config, model="openai:gpt-5")

    with pytest.raises(LlmError, match="provider:model"):
        chat_model("lead", config, model="claude-sonnet-5-5")


def test_test_chat_model_hook_injects_a_fake_without_requiring_an_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[ModelRole, str]] = []
    sentinel = object()

    def inject(role: ModelRole, cfg: Config, model_spec: str) -> object:
        seen.append((role, model_spec))
        return sentinel

    monkeypatch.setattr(llm, "test_chat_model", inject)

    result = chat_model("specialist", _config_with_key(tmp_path))

    assert result is sentinel
    assert seen == [(ModelRole.SPECIALIST, "anthropic:claude-haiku-5-5")]
