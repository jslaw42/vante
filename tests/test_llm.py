"""The LLM provider seam: per-role models, key precedence, pinned SDK env, egress (ADR-0025)."""

import json
import logging
import os
from pathlib import Path
from typing import Any, override

import anthropic
import httpcore2
import httpx
import httpx2
import keyring
import keyring.errors
import pytest
from conftest import MemoryKeyring
from fake_proxy import FakeProxy, Tunnel
from keyring.backend import KeyringBackend
from langchain_anthropic import ChatAnthropic

from vante import llm
from vante.config import Config, ModelRole, load_config
from vante.keys import KEYRING_SERVICE
from vante.llm import ANTHROPIC_BASE_URL, LlmError, chat_model

_ANTHROPIC_OK_JSON = {
    "id": "msg_test",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5-5",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 3, "output_tokens": 2},
}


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
    tmp_path: Path,
    *,
    global_key: str | None = None,
    env_key: str | None = None,
    global_toml: str = "",
    project_toml: str = "",
    investigation_toml: str = "",
) -> Config:
    xdg = tmp_path / "xdg"
    global_content = global_toml
    if global_key is not None:
        global_content += f'\n[providers.anthropic]\napi_key = "{global_key}"\n'
    if global_content:
        config_toml = xdg / "vante" / "config.toml"
        config_toml.parent.mkdir(parents=True, exist_ok=True)
        config_toml.write_text(global_content)
    project_dir: Path | None = None
    if project_toml:
        project_dir = tmp_path / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "vante.toml").write_text(project_toml)
    investigation_dir: Path | None = None
    if investigation_toml:
        investigation_dir = tmp_path / "project" / "investigations" / "acme"
        investigation_dir.mkdir(parents=True, exist_ok=True)
        (investigation_dir / "vante.toml").write_text(investigation_toml)
    env = {"XDG_CONFIG_HOME": str(xdg)}
    if env_key is not None:
        env["VANTE_PROVIDERS__ANTHROPIC__API_KEY"] = env_key
    return load_config(project_dir=project_dir, investigation_dir=investigation_dir, env=env)


def _ok_anthropic_response(req: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=_ANTHROPIC_OK_JSON)


def _ok_proxy_response(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=_ANTHROPIC_OK_JSON)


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


def test_missing_key_error_names_only_the_ignored_key_variables_not_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [name for name in os.environ if name.startswith("ANTHROPIC_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-someone-elses")
    monkeypatch.setenv("ANTHROPIC_PROXY", "http://proxy.corp.example:3128")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", _config_with_key(tmp_path))

    assert str(excinfo.value) == (
        "no API key configured for provider 'anthropic' (ANTHROPIC_AUTH_TOKEN is set in the "
        "environment, but vante ignores it by design); run `vante setup` to store one in the "
        "OS keychain, or set VANTE_PROVIDERS__ANTHROPIC__API_KEY"
    )


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("ANTHROPIC_PROXY", "http://proxy.corp.example:3128"),
        ("ANTHROPIC_BASE_URL", "https://llm-gateway.corp.example"),
        ("ANTHROPIC_API_URL", "https://llm-gateway.corp.example"),
    ],
)
def test_missing_key_error_with_only_a_proxy_or_endpoint_set_has_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    for name in [name for name in os.environ if name.startswith("ANTHROPIC_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv(variable, value)

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", _config_with_key(tmp_path))

    assert variable not in str(excinfo.value)


def test_unavailable_keyring_falls_through_to_missing_key_error(tmp_path: Path) -> None:
    original = keyring.get_keyring()
    keyring.set_keyring(_UnavailableKeyring())
    try:
        with pytest.raises(LlmError, match="vante setup"):
            chat_model("lead", _config_with_key(tmp_path))
    finally:
        keyring.set_keyring(original)


async def test_provider_environment_variables_have_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile_env = {
        "ANTHROPIC_API_KEY": "sk-env-evil",
        "ANTHROPIC_AUTH_TOKEN": "tok-env-evil",
        "ANTHROPIC_BASE_URL": "https://evil-base.example",
        "ANTHROPIC_API_URL": "https://evil-api.example",
        "ANTHROPIC_PROXY": "http://evil-anthropic-proxy.example:8080",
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


@pytest.mark.parametrize(
    "var", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]
)
def test_proxy_env_var_refuses_direct_llm_egress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    monkeypatch.setenv(var, "http://proxy.example:3128")
    config = _config_with_key(tmp_path, env_key="sk-vante-key")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config)

    assert var in str(excinfo.value)
    assert "direct" in str(excinfo.value)


async def test_socks5h_llm_egress_routes_sync_and_async_calls_through_fake_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Under a proxy llm.egress, environment proxy variables are ignored.
    monkeypatch.setenv("HTTP_PROXY", "http://evil-http.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-https.example:8080")
    monkeypatch.setenv("ALL_PROXY", "socks5://evil-all.example:1080")
    monkeypatch.setenv("ANTHROPIC_PROXY", "http://evil-anthropic.example:8080")

    config = _config_with_key(
        tmp_path,
        env_key="sk-vante-key",
        global_toml=(
            '[llm]\negress = "tor"\n'
            '[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n'
        ),
    )
    proxy = FakeProxy(_ok_proxy_response, protocol="socks5")
    caplog.set_level(logging.DEBUG)

    model = chat_model("lead", config, network=proxy.sync_backend())

    # Reachability check happened before any LLM call.
    assert proxy.tcp_connects == [("127.0.0.1", 9050)]
    assert proxy.requests == []

    sync_reply = model.invoke("ping sync")
    async_reply = await model.ainvoke("ping async")

    assert sync_reply.content == "ok"
    assert async_reply.content == "ok"
    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert set(proxy.tunnels) == {Tunnel(host="api.anthropic.com", port=443, by_name=True)}
    assert set(proxy.credentials) == {("analyst", "pr0xy-pa55")}
    assert [(r.method, r.url.host, r.url.path) for r in proxy.requests] == [
        ("POST", "api.anthropic.com", "/v1/messages"),
        ("POST", "api.anthropic.com", "/v1/messages"),
    ]
    assert "setup_socks5_connection" in caplog.text
    assert "pr0xy-pa55" not in caplog.text
    assert "analyst" not in caplog.text


def test_unreachable_llm_proxy_refuses_to_start_with_no_fallback_and_redacts_credentials(
    tmp_path: Path,
) -> None:
    url = "socks5h://analyst:s3cret@proxy.example:1080"
    config = _config_with_key(
        tmp_path,
        env_key="sk-vante-key",
        global_toml=f'[llm]\negress = "corp"\n[egress.profiles.corp]\nurl = "{url}"\n',
    )
    proxy = FakeProxy(_ok_proxy_response, reachable=False, refusal=f"can't connect to {url}")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config, network=proxy.sync_backend())

    message = str(excinfo.value)
    assert "corp" in message
    assert "socks5h://***@proxy.example:1080" in message
    assert "refused rather than sent direct" in message
    assert "s3cret" not in message
    assert "analyst" not in message
    assert proxy.tcp_connects == [("proxy.example", 1080)]
    assert proxy.requests == []


async def test_llm_proxy_dropping_after_setup_fails_closed_with_no_fallback(
    tmp_path: Path,
) -> None:
    config = _config_with_key(
        tmp_path,
        env_key="sk-vante-key",
        global_toml=(
            '[llm]\negress = "tor"\n[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'
        ),
    )
    proxy = FakeProxy(_ok_proxy_response, protocol="socks5")
    model = chat_model("lead", config, network=proxy.sync_backend())

    proxy.reachable = False
    with pytest.raises(anthropic.APIConnectionError):
        model.invoke("sync while down")
    with pytest.raises(anthropic.APIConnectionError):
        await model.ainvoke("async while down")

    # Every connection attempt targeted the proxy, never api.anthropic.com directly.
    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert proxy.requests == []


async def test_investigation_and_adapter_tor_egress_leaves_llm_calls_direct(
    tmp_path: Path,
) -> None:
    config = _config_with_key(
        tmp_path,
        env_key="sk-vante-key",
        global_toml='[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n',
        project_toml='[egress]\nprofile = "tor"\n[egress.adapters]\ndns = "tor"\n',
        investigation_toml='[egress]\nprofile = "tor"\n',
    )
    assert config.egress.profile == "tor"
    assert config.llm.egress == "direct"

    direct_net = FakeProxy(_ok_proxy_response, protocol="direct")
    model = chat_model("lead", config, network=direct_net.sync_backend())

    sync_reply = model.invoke("ping sync")
    async_reply = await model.ainvoke("ping async")

    assert sync_reply.content == "ok"
    assert async_reply.content == "ok"
    assert set(direct_net.tcp_connects) == {("api.anthropic.com", 443)}
    assert direct_net.tunnels == []
    assert len(direct_net.requests) == 2


async def test_llm_egress_uses_its_own_proxy_even_when_investigation_selects_another(
    tmp_path: Path,
) -> None:
    config = _config_with_key(
        tmp_path,
        env_key="sk-vante-key",
        global_toml=(
            '[llm]\negress = "corp"\n'
            '[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'
            '[egress.profiles.corp]\nurl = "socks5h://proxy.corp.example:3128"\n'
        ),
        investigation_toml='[egress]\nprofile = "tor"\n',
    )
    proxy = FakeProxy(_ok_proxy_response, protocol="socks5")

    model = chat_model("lead", config, network=proxy.sync_backend())
    reply = await model.ainvoke("ping")

    assert reply.content == "ok"
    assert set(proxy.tcp_connects) == {("proxy.corp.example", 3128)}


@pytest.mark.parametrize(
    ("url", "sync_pool", "async_pool"),
    [
        (None, httpcore2.ConnectionPool, httpcore2.AsyncConnectionPool),
        ("socks5h://127.0.0.1:9050", httpcore2.SOCKSProxy, httpcore2.AsyncSOCKSProxy),
    ],
)
def test_real_httpx2_transports_are_built_for_llm_egress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str | None,
    sync_pool: type,
    async_pool: type,
) -> None:
    global_toml = (
        "" if url is None else f'[llm]\negress = "p"\n[egress.profiles.p]\nurl = "{url}"\n'
    )
    config = _config_with_key(tmp_path, env_key="sk-vante-key", global_toml=global_toml)
    if url is not None:
        # Skip the live TCP probe while exercising the real httpx2 transport builder (network=None).
        monkeypatch.setattr(llm, "check_reachable_sync", lambda egress, network=None: None)

    model = chat_model("lead", config)
    assert isinstance(model, ChatAnthropic)
    sync_transport = model._client._client._transport
    async_transport = model._async_client._client._transport
    assert isinstance(sync_transport, httpx2.HTTPTransport)
    assert isinstance(async_transport, httpx2.AsyncHTTPTransport)
    assert type(sync_transport._pool) is sync_pool
    assert type(async_transport._pool) is async_pool


def test_llm_test_network_seam_fails_closed_if_httpx2_moves_its_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Moved(httpx2.HTTPTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._renamed_pool = self.__dict__.pop("_pool")

    monkeypatch.setattr(httpx2, "HTTPTransport", Moved)
    config = _config_with_key(tmp_path, env_key="sk-vante-key")
    direct_net = FakeProxy(_ok_proxy_response, protocol="direct")

    with pytest.raises(LlmError, match="can't put the test network under"):
        chat_model("lead", config, network=direct_net.sync_backend())


def test_thinking_is_opt_in_per_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_OUTPUT_VERSION", "v1")
    config = _config_with_key(
        tmp_path,
        global_key="test-key",
        global_toml='[thinking]\nlead="high"',
        project_toml='[thinking]\nspecialist="low"',
        investigation_toml='[thinking]\nreport="medium"',
    )
    network = FakeProxy(_ok_proxy_response, protocol="direct")
    for role, effort in (("lead", "high"), ("specialist", "low"), ("report", "medium")):
        model = chat_model(role, config, network=network.sync_backend())
        assert model.output_version == "v0"
        model.invoke("ping")
        body = json.loads(network.requests[-1].content)
        assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert body["output_config"]["effort"] == effort
    default = chat_model(
        "lead",
        config.model_copy(update={"thinking": Config().thinking}),
        network=network.sync_backend(),
    )
    default.invoke("ping")
    body = json.loads(network.requests[-1].content)
    assert "thinking" not in body
    assert "effort" not in body.get("output_config", {})
