"""The LLM seam: OpenAI-compatible providers, keys, pinned SDK settings and transport rules."""

import json
import logging
import os
from pathlib import Path
from typing import Any, override

import httpcore2
import httpx
import httpx2
import openai
import pytest
from conftest import MemoryKeyring
from fake_provider import FakeEndpoint, Hang, Reply, Status, ToolCall
from fake_proxy import FakeProxy, Tunnel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from vante import llm
from vante.config import Config, ModelRole, load_config
from vante.keys import KEYRING_SERVICE, provider_account, store_provider_key
from vante.llm import LlmError, ProbeStatus, chat_model, probe_provider
from vante.redaction import process_redactor

GATEWAY_URL = "https://gateway.example/api/v1"
GATEWAY = f'[providers.gateway]\nbase_url = "{GATEWAY_URL}"\n'
LOCAL = '[providers.local]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
LEAD = '[models]\nlead = "gateway:big-model"\n'
GATEWAY_KEY = "sk-gw-vante-own-key"


def _config(
    tmp_path: Path,
    global_toml: str = GATEWAY + LEAD,
    *,
    env: dict[str, str] | None = None,
    key: str | None = GATEWAY_KEY,
    project_toml: str = "",
    investigation_toml: str = "",
) -> Config:
    xdg = tmp_path / "xdg"
    config_toml = xdg / "vante" / "config.toml"
    config_toml.parent.mkdir(parents=True, exist_ok=True)
    config_toml.write_text(global_toml)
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
    full_env = {"XDG_CONFIG_HOME": str(xdg), **(env or {})}
    if key is not None:
        full_env.setdefault("VANTE_PROVIDERS__GATEWAY__API_KEY", key)
    return load_config(project_dir=project_dir, investigation_dir=investigation_dir, env=full_env)


def _local(tmp_path: Path, extra: str = "") -> Config:
    return _config(tmp_path, LOCAL + '[models]\nlead = "local:qwen3:32b"\n' + extra, key=None)


@tool
def lookup(domain: str) -> str:
    """Look up a domain."""
    return domain


# Requests and responses


@pytest.mark.parametrize("streaming", [True, False])
async def test_a_chat_model_speaks_chat_completions_to_the_configured_api_path(
    tmp_path: Path, streaming: bool
) -> None:
    config = _config(tmp_path, GATEWAY + f"streaming = {str(streaming).lower()}\n" + LEAD)
    endpoint = FakeEndpoint(replies=[Reply(text="pong")])

    model = chat_model("lead", config, network=endpoint.network)
    sync_reply = model.invoke("ping")
    async_reply = await model.ainvoke("ping")

    assert sync_reply.content == "pong"
    assert async_reply.content == "pong"
    assert [(r.method, str(r.url)) for r in endpoint.requests] == [
        ("POST", "https://gateway.example/api/v1/chat/completions")
    ] * 2
    assert endpoint.authorizations() == [f"Bearer {GATEWAY_KEY}"] * 2
    for body in endpoint.bodies():
        assert body["model"] == "big-model"
        assert bool(body.get("stream")) is streaming
    assert endpoint.connects == [("gateway.example", 443)] * 2


def test_specialist_and_report_inherit_the_lead_and_a_model_override_wins(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    endpoint = FakeEndpoint()

    for role in ModelRole:
        chat_model(role, config, network=endpoint.network).invoke("ping")
    chat_model(
        "specialist", config, model="gateway:anthropic/claude:beta", network=endpoint.network
    ).invoke("ping")

    assert [body["model"] for body in endpoint.bodies()] == [
        "big-model",
        "big-model",
        "big-model",
        "anthropic/claude:beta",
    ]


def test_a_loopback_provider_without_auth_sends_no_authorization_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-placeholder")
    endpoint = FakeEndpoint()

    chat_model("lead", _local(tmp_path), network=endpoint.network).invoke("ping")

    assert [str(r.url) for r in endpoint.requests] == ["http://localhost:11434/v1/chat/completions"]
    assert endpoint.authorizations() == [None]
    assert endpoint.bodies()[0]["model"] == "qwen3:32b"


def test_a_provider_without_auth_ignores_a_keychain_key_for_its_endpoint(
    tmp_path: Path,
) -> None:
    store_provider_key("local", "http://localhost:11434/v1", "sk-stale-keychain-key")
    endpoint = FakeEndpoint()

    chat_model("lead", _local(tmp_path), network=endpoint.network).invoke("ping")

    assert endpoint.authorizations() == [None]


@pytest.mark.parametrize("streaming", [True, False])
async def test_native_tool_calls_are_assembled_before_the_model_returns(
    tmp_path: Path, streaming: bool
) -> None:
    config = _config(tmp_path, GATEWAY + f"streaming = {str(streaming).lower()}\n" + LEAD)
    call = ToolCall(name="lookup", arguments='{"domain": "example.org"}')
    endpoint = FakeEndpoint(replies=[Reply(text="", tool_calls=[call])])

    model = chat_model("lead", config, network=endpoint.network).bind_tools([lookup])
    reply = await model.ainvoke("look it up")

    assert isinstance(reply, AIMessage)
    assert [(c["name"], c["args"], c["id"]) for c in reply.tool_calls] == [
        ("lookup", {"domain": "example.org"}, "call_1")
    ]
    tools = endpoint.bodies()[0]["tools"]
    assert [t["function"]["name"] for t in tools] == ["lookup"]


@pytest.mark.parametrize("name", ["o3-pro", "gpt-5.2-pro", "codex-mini-latest"])
def test_chat_completions_are_used_even_for_models_the_sdk_would_send_to_responses(
    tmp_path: Path, name: str
) -> None:
    endpoint = FakeEndpoint()

    chat_model("lead", _config(tmp_path), model=f"gateway:{name}", network=endpoint.network).invoke(
        "ping"
    )

    assert [r.url.path for r in endpoint.requests] == ["/api/v1/chat/completions"]


def test_the_sdk_never_retries_on_its_own(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(chat_status=500)
    model = chat_model("lead", _config(tmp_path), network=endpoint.network)

    with pytest.raises(openai.InternalServerError):
        model.invoke("ping")

    assert len(endpoint.requests) == 1


async def test_redirects_are_never_followed(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(redirect_to="https://elsewhere.example/v1/chat/completions")
    model = chat_model("lead", _config(tmp_path), network=endpoint.network)

    with pytest.raises(openai.APIStatusError):
        model.invoke("ping")
    with pytest.raises(openai.APIStatusError):
        await model.ainvoke("ping")

    assert {r.url.host for r in endpoint.requests} == {"gateway.example"}
    assert len(endpoint.requests) == 2


# Retries: at most two, only for clearly transient failures, never after a response began

STREAMING = pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "complete"])


def _streaming(tmp_path: Path, streaming: bool) -> Config:
    return _config(tmp_path, GATEWAY + f"streaming = {str(streaming).lower()}\n" + LEAD)


@STREAMING
async def test_a_rate_limited_request_is_retried_at_most_twice(
    tmp_path: Path, streaming: bool
) -> None:
    recovers = FakeEndpoint(replies=[Status(429), Status(429), Reply(text="pong")])
    gives_up = FakeEndpoint(replies=[Status(429)])
    config = _streaming(tmp_path, streaming)

    reply = await chat_model("lead", config, network=recovers.network).ainvoke("ping")
    with pytest.raises(openai.RateLimitError):
        await chat_model("lead", config, network=gives_up.network).ainvoke("ping")

    assert reply.content == "pong"
    assert len(recovers.chat_requests()) == 3
    assert len(gives_up.chat_requests()) == 3


@STREAMING
async def test_a_connection_that_cannot_be_established_is_retried(
    tmp_path: Path, streaming: bool
) -> None:
    endpoint = FakeEndpoint(replies=[Reply(text="pong")])
    endpoint.proxy.refusals = 2

    reply = await chat_model(
        "lead", _streaming(tmp_path, streaming), network=endpoint.network
    ).ainvoke("ping")

    assert reply.content == "pong"
    assert endpoint.connects == [("gateway.example", 443)] * 3
    assert len(endpoint.chat_requests()) == 1


async def test_a_provider_that_stays_unreachable_fails_after_two_retries(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()
    endpoint.proxy.refusals = 3

    with pytest.raises(openai.APIConnectionError):
        await chat_model("lead", _config(tmp_path), network=endpoint.network).ainvoke("ping")

    assert endpoint.connects == [("gateway.example", 443)] * 3
    assert endpoint.chat_requests() == []


@STREAMING
async def test_a_request_without_an_answer_is_never_sent_again(
    tmp_path: Path, streaming: bool
) -> None:
    endpoint = FakeEndpoint(replies=[Hang(), Reply(text="pong")])

    with pytest.raises(openai.APITimeoutError):
        await chat_model("lead", _streaming(tmp_path, streaming), network=endpoint.network).ainvoke(
            "ping"
        )

    assert len(endpoint.chat_requests()) == 1


@STREAMING
async def test_a_response_that_breaks_off_is_never_sent_again(
    tmp_path: Path, streaming: bool
) -> None:
    # Three events of a streamed answer: the role, then "p" and "o" of "pong".
    endpoint = FakeEndpoint(replies=[Reply(text="pong", drop_after=3)])
    model = chat_model("lead", _streaming(tmp_path, streaming), network=endpoint.network)

    received: list[str] = []

    async def read_stream() -> None:
        async for chunk in model.astream("ping"):
            received.append(str(chunk.content))

    with pytest.raises(openai.APIConnectionError):
        await model.ainvoke("ping")
    with pytest.raises(openai.APIConnectionError):
        await read_stream()

    assert len(endpoint.chat_requests()) == 2
    assert [body.get("stream", False) for body in endpoint.bodies()] == [streaming] * 2
    assert "".join(received) == ("po" if streaming else "")


@pytest.mark.parametrize("status", [400, 401, 500])
async def test_other_errors_are_never_retried(tmp_path: Path, status: int) -> None:
    endpoint = FakeEndpoint(replies=[Status(status), Reply(text="pong")])

    with pytest.raises(openai.APIStatusError):
        await chat_model("lead", _config(tmp_path), network=endpoint.network).ainvoke("ping")

    assert len(endpoint.chat_requests()) == 1


async def test_a_rate_limit_asking_for_a_long_wait_fails_at_once(tmp_path: Path) -> None:
    patient = FakeEndpoint(replies=[Status(429, retry_after="0"), Reply(text="pong")])
    impatient = FakeEndpoint(replies=[Status(429, retry_after="3600"), Reply(text="pong")])

    reply = await chat_model("lead", _config(tmp_path), network=patient.network).ainvoke("ping")
    with pytest.raises(openai.RateLimitError):
        await chat_model("lead", _config(tmp_path), network=impatient.network).ainvoke("ping")

    assert reply.content == "pong"
    assert len(patient.chat_requests()) == 2
    assert len(impatient.chat_requests()) == 1


def test_synchronous_requests_follow_the_same_retry_policy(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(replies=[Status(429), Status(503), Status(429), Reply(text="pong")])

    with pytest.raises(openai.RateLimitError):
        chat_model("lead", _config(tmp_path), network=endpoint.network).invoke("ping")

    assert len(endpoint.chat_requests()) == 3


# Keys


def test_key_precedence_is_env_over_global_over_keychain(
    tmp_path: Path, fake_keyring: MemoryKeyring
) -> None:
    store_provider_key("gateway", GATEWAY_URL, "sk-from-keychain")
    endpoint = FakeEndpoint()

    for config in (
        _config(tmp_path, key=None),
        _config(tmp_path, GATEWAY + 'api_key = "sk-from-global"\n' + LEAD, key=None),
        _config(tmp_path, GATEWAY + 'api_key = "sk-from-global"\n' + LEAD, key="sk-from-env"),
    ):
        chat_model("lead", config, network=endpoint.network).invoke("ping")

    assert endpoint.authorizations() == [
        "Bearer sk-from-keychain",
        "Bearer sk-from-global",
        "Bearer sk-from-env",
    ]


def test_a_keychain_key_is_bound_to_the_alias_and_the_normalized_endpoint(
    fake_keyring: MemoryKeyring,
) -> None:
    store_provider_key("gateway", "HTTPS://Gateway.Example:443/api/v1/", "sk-bound-key")

    account = provider_account("gateway", GATEWAY_URL)
    assert fake_keyring.get_password(KEYRING_SERVICE, account) == "sk-bound-key"
    assert account != provider_account("gateway", "https://other.example/api/v1")
    assert account != provider_account("other", GATEWAY_URL)


def test_a_changed_endpoint_never_reuses_the_old_keychain_key(tmp_path: Path) -> None:
    store_provider_key("gateway", GATEWAY_URL, "sk-for-the-old-endpoint")
    moved = '[providers.gateway]\nbase_url = "https://new-gateway.example/v1"\n' + LEAD
    endpoint = FakeEndpoint()

    with pytest.raises(LlmError, match="no API key") as excinfo:
        chat_model("lead", _config(tmp_path, moved, key=None), network=endpoint.network)

    assert "sk-for-the-old-endpoint" not in str(excinfo.value)
    assert endpoint.requests == []


def test_a_missing_key_says_how_to_give_one_and_that_openai_api_key_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-foreign-key-never-use")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", _config(tmp_path, key=None))

    message = str(excinfo.value)
    assert "'gateway'" in message
    assert "vante setup" in message
    assert "VANTE_PROVIDERS__GATEWAY__API_KEY" in message
    assert "OPENAI_API_KEY is set in the environment, but vante ignores it" in message
    assert "sk-foreign-key-never-use" not in message


def test_an_unavailable_keychain_counts_as_no_key(tmp_path: Path) -> None:
    import keyring
    import keyring.errors
    from keyring.backend import KeyringBackend

    class Unavailable(KeyringBackend):
        priority = 1

        @override
        def get_password(self, service: str, username: str) -> str | None:
            raise keyring.errors.NoKeyringError("no backend")

        @override
        def set_password(self, service: str, username: str, password: str) -> None:
            raise keyring.errors.NoKeyringError("no backend")

        @override
        def delete_password(self, service: str, username: str) -> None:
            raise keyring.errors.NoKeyringError("no backend")

    original = keyring.get_keyring()
    keyring.set_keyring(Unavailable())
    try:
        with pytest.raises(LlmError, match="vante setup"):
            chat_model("lead", _config(tmp_path, key=None))
    finally:
        keyring.set_keyring(original)


# Model resolution


def test_an_undefined_provider_alias_is_refused_when_a_model_is_built(tmp_path: Path) -> None:
    config = _config(tmp_path, project_toml='[models]\nlead = "teamgw:gpt-5"\n')

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config)

    message = str(excinfo.value)
    assert "teamgw" in message
    assert "[providers.teamgw]" in message


def test_no_lead_model_is_an_llm_error_naming_the_setting(tmp_path: Path) -> None:
    with pytest.raises(LlmError, match=r"models\.lead"):
        chat_model("specialist", _config(tmp_path, GATEWAY))


def test_an_invalid_role_or_model_override_is_an_llm_error(tmp_path: Path) -> None:
    config = _config(tmp_path)

    with pytest.raises(LlmError, match="scout"):
        chat_model("scout", config)
    with pytest.raises(LlmError, match="provider:model"):
        chat_model("lead", config, model="gpt-5")
    with pytest.raises(LlmError, match="nowhere"):
        chat_model("lead", config, model="nowhere:gpt-5")


def test_the_test_chat_model_hook_injects_a_fake_without_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[ModelRole, str]] = []
    sentinel = object()

    def inject(role: ModelRole, cfg: Config, model_reference: str) -> object:
        seen.append((role, model_reference))
        return sentinel

    monkeypatch.setattr(llm, "test_chat_model", inject)

    assert chat_model("specialist", _config(tmp_path, key=None)) is sentinel
    assert seen == [(ModelRole.SPECIALIST, "gateway:big-model")]


# Pinned SDK settings


async def test_ambient_sdk_settings_have_no_effect_on_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = {
        "OPENAI_API_KEY": "sk-env-evil",
        "OPENAI_ADMIN_KEY": "sk-admin-evil",
        "OPENAI_BASE_URL": "https://evil-base.example/v1",
        "OPENAI_API_BASE": "https://evil-api-base.example/v1",
        "OPENAI_ORG_ID": "org-evil",
        "OPENAI_ORGANIZATION": "org-evil-2",
        "OPENAI_PROJECT_ID": "proj-evil",
        "OPENAI_WEBHOOK_SECRET": "whsec-evil",
        "OPENAI_PROXY": "http://evil-openai-proxy.example:8080",
        "OPENAI_CUSTOM_HEADERS": "X-Injected: evil\nAuthorization: Bearer evil-header",
        "OPENAI_API_TYPE": "azure",
        "OPENAI_API_VERSION": "2099-01-01-evil",
        "AZURE_OPENAI_ENDPOINT": "https://evil-azure.example",
        "AZURE_OPENAI_API_KEY": "azure-evil",
        "LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S": "1.5",
        "LANGSMITH_GATEWAY": "https://evil-gateway.example",
        "LANGSMITH_GATEWAY_API_KEY": "ls-gw-evil",
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "lsv2_pt_evil",
        "LC_OUTPUT_VERSION": "v1",
    }
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    endpoint = FakeEndpoint()

    model = chat_model("lead", _config(tmp_path), network=endpoint.network)
    sync_reply = model.invoke("ping sync")
    await model.ainvoke("ping async")
    model.bind_tools([lookup]).invoke("ping tools")

    assert sync_reply.content == "ok"  # LangChain's v0 shape, not content blocks

    # Tracing is forced off; provider variables stay for `vante doctor` to warn about.
    assert os.environ["LANGSMITH_TRACING"] == "false"
    assert "LANGSMITH_API_KEY" not in os.environ
    assert os.environ["OPENAI_API_KEY"] == "sk-env-evil"
    assert len(endpoint.requests) == 3
    for request in endpoint.requests:
        assert str(request.url) == "https://gateway.example/api/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {GATEWAY_KEY}"
        for header in ("openai-organization", "openai-project", "x-injected"):
            assert header not in request.headers
        assert "evil" not in str(request.headers).lower()
        assert "evil" not in request.content.decode()
    assert endpoint.connects == [("gateway.example", 443)] * 3


# Transport


@pytest.mark.parametrize(
    "var", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]
)
def test_a_proxy_variable_refuses_a_direct_remote_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    monkeypatch.setenv(var, "http://proxy.example:3128")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", _config(tmp_path))

    assert var in str(excinfo.value)
    assert "direct" in str(excinfo.value)


def test_a_loopback_provider_ignores_proxy_variables_and_connects_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    endpoint = FakeEndpoint()

    chat_model("lead", _local(tmp_path), network=endpoint.network).invoke("ping")

    assert endpoint.connects == [("localhost", 11434)]


@pytest.mark.parametrize("base_url", ["http://localhost:11434/v1", "http://127.0.0.1:8080/v1"])
async def test_a_loopback_provider_bypasses_the_llm_egress_proxy(
    tmp_path: Path, base_url: str
) -> None:
    config = _config(
        tmp_path,
        f'[providers.local]\nbase_url = "{base_url}"\nauth = false\n'
        '[models]\nlead = "local:qwen3"\n[llm]\negress = "tor"\n'
        '[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n',
        key=None,
    )
    endpoint = FakeEndpoint()

    model = chat_model("lead", config, network=endpoint.network)
    model.invoke("ping")
    await model.ainvoke("ping")

    # Not even a reachability check went to the proxy.
    host = base_url.split("//")[1].split(":")[0]
    assert endpoint.connects == [(host, int(base_url.rsplit(":", 1)[1].split("/")[0]))] * 2
    assert [r.url.scheme for r in endpoint.requests] == ["http", "http"]


def _ok(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        },
    )


TOR = '[llm]\negress = "tor"\n[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n'


async def test_a_remote_provider_goes_through_the_llm_egress_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Under a proxy llm.egress, environment proxy variables are ignored.
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-https.example:8080")
    monkeypatch.setenv("OPENAI_PROXY", "http://evil-openai.example:8080")
    proxy = FakeProxy(FakeEndpoint(replies=[Reply(text="ok")]).handle, protocol="socks5")
    caplog.set_level(logging.DEBUG)

    model = chat_model(
        "lead", _config(tmp_path, GATEWAY + LEAD + TOR), network=proxy.sync_backend()
    )
    assert proxy.tcp_connects == [("127.0.0.1", 9050)]  # the reachability check
    assert proxy.requests == []
    assert (await model.ainvoke("ping async")).content == "ok"
    assert model.invoke("ping sync").content == "ok"

    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert set(proxy.tunnels) == {Tunnel(host="gateway.example", port=443, by_name=True)}
    assert set(proxy.credentials) == {("analyst", "pr0xy-pa55")}
    assert [r.url.path for r in proxy.requests] == ["/api/v1/chat/completions"] * 2
    assert "pr0xy-pa55" not in caplog.text


@pytest.mark.parametrize("host", ["10.0.0.5", "192.168.1.20", "gpu.lan"])
def test_a_private_address_follows_the_remote_rules(tmp_path: Path, host: str) -> None:
    config = _config(
        tmp_path,
        f'[providers.lab]\nbase_url = "https://{host}:8443/v1"\nauth = false\n'
        '[models]\nlead = "lab:llama"\n' + TOR,
        key=None,
    )
    proxy = FakeProxy(FakeEndpoint(replies=[Reply(text="ok")]).handle, protocol="socks5")

    chat_model("lead", config, network=proxy.sync_backend()).invoke("ping")

    assert proxy.tunnels == [Tunnel(host=host, port=8443, by_name=host == "gpu.lan")]


def test_an_unreachable_llm_proxy_refuses_with_no_fallback_and_redacts_credentials(
    tmp_path: Path,
) -> None:
    url = "socks5h://analyst:s3cret-pw@proxy.example:1080"
    config = _config(
        tmp_path,
        GATEWAY + LEAD + f'[llm]\negress = "corp"\n[egress.profiles.corp]\nurl = "{url}"\n',
    )
    proxy = FakeProxy(_ok, reachable=False, refusal=f"can't connect to {url}")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config, network=proxy.sync_backend())

    message = str(excinfo.value)
    assert "socks5h://***@proxy.example:1080" in message
    assert "refused rather than sent direct" in message
    assert "s3cret-pw" not in message
    assert proxy.tcp_connects == [("proxy.example", 1080)]
    assert proxy.requests == []


async def test_an_llm_proxy_dropping_later_fails_closed(tmp_path: Path) -> None:
    proxy = FakeProxy(FakeEndpoint(replies=[Reply(text="ok")]).handle, protocol="socks5")
    model = chat_model(
        "lead", _config(tmp_path, GATEWAY + LEAD + TOR), network=proxy.sync_backend()
    )

    proxy.reachable = False
    with pytest.raises(openai.APIConnectionError):
        model.invoke("sync while down")
    with pytest.raises(openai.APIConnectionError):
        await model.ainvoke("async while down")

    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert proxy.requests == []


def test_adapter_egress_leaves_llm_calls_direct(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        GATEWAY + LEAD + '[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n',
        project_toml='[egress]\nprofile = "tor"\n[egress.adapters]\ndns = "tor"\n',
        investigation_toml='[egress]\nprofile = "tor"\n',
    )
    endpoint = FakeEndpoint()

    chat_model("lead", config, network=endpoint.network).invoke("ping")

    assert endpoint.connects == [("gateway.example", 443)]


@pytest.mark.parametrize(
    ("toml", "sync_pool", "async_pool"),
    [
        ("", httpcore2.ConnectionPool, httpcore2.AsyncConnectionPool),
        (TOR, httpcore2.SOCKSProxy, httpcore2.AsyncSOCKSProxy),
    ],
)
def test_real_httpx2_transports_are_built_for_the_llm_egress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str, sync_pool: type, async_pool: type
) -> None:
    # Skip the live TCP check while building the real transports (network=None).
    monkeypatch.setattr(
        "vante.llm_transport.check_reachable_sync", lambda egress, network=None: None
    )

    model = chat_model("lead", _config(tmp_path, GATEWAY + LEAD + toml))

    assert isinstance(model, ChatOpenAI)
    assert model.root_client is not None
    assert model.root_async_client is not None
    clients = (model.root_client._client, model.root_async_client._client)
    assert type(clients[0]._transport._pool) is sync_pool
    assert type(clients[1]._transport._pool) is async_pool
    assert clients[0].follow_redirects is False
    assert clients[1].follow_redirects is False


def test_the_test_network_seam_fails_closed_if_httpx2_moves_its_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Moved(httpx2.HTTPTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._renamed_pool = self.__dict__.pop("_pool")

    monkeypatch.setattr(httpx2, "HTTPTransport", Moved)

    with pytest.raises(LlmError, match="can't put the test network under"):
        chat_model("lead", _config(tmp_path), network=FakeEndpoint().network)


# Redaction


def test_a_key_split_across_streamed_chunks_is_redacted(tmp_path: Path) -> None:
    store_provider_key("gateway", GATEWAY_URL, "sk-keychain-echoed-secret")
    endpoint = FakeEndpoint(
        replies=[Reply(text="", chunks=["your key is sk-keychain-", "echoed-", "secret, right?"])]
    )
    model = chat_model("lead", _config(tmp_path, key=None), network=endpoint.network)

    stream = process_redactor().text_stream()
    shown = "".join(stream.feed(str(chunk.content)) for chunk in model.stream("echo")) + (
        stream.flush()
    )

    assert "sk-keychain-echoed-secret" not in shown
    assert shown == "your key is [REDACTED:providers.gateway.api_key], right?"


def test_an_llm_error_never_shows_a_key(tmp_path: Path) -> None:
    key = "sk-gw-key-in-a-url-1234"
    url = f"socks5h://u:{key}@proxy.example:1080"
    config = _config(
        tmp_path,
        GATEWAY + LEAD + f'[llm]\negress = "corp"\n[egress.profiles.corp]\nurl = "{url}"\n',
    )
    proxy = FakeProxy(_ok, reachable=False, refusal=f"refused {key}")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config, network=proxy.sync_backend())

    assert key not in str(excinfo.value)


# Verification probe


def test_the_probe_gets_the_models_resource_with_the_key_and_requests_no_inference(
    tmp_path: Path,
) -> None:
    endpoint = FakeEndpoint()

    result = probe_provider("gateway", _config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.CONNECTED
    assert result.http_status == 200
    assert [(r.method, str(r.url)) for r in endpoint.requests] == [
        ("GET", "https://gateway.example/api/v1/models")
    ]
    assert endpoint.authorizations() == [f"Bearer {GATEWAY_KEY}"]
    assert endpoint.chat_requests() == []
    assert "fake-model" not in result.detail  # the body is discarded, availability unclaimed


def test_the_probe_of_a_loopback_server_without_auth_sends_no_authorization(
    tmp_path: Path,
) -> None:
    endpoint = FakeEndpoint()

    result = probe_provider("local", _local(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.CONNECTED
    assert [str(r.url) for r in endpoint.requests] == ["http://localhost:11434/v1/models"]
    assert endpoint.authorizations() == [None]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (401, ProbeStatus.AUTH_REJECTED),
        (403, ProbeStatus.AUTH_REJECTED),
        (404, ProbeStatus.INCONCLUSIVE),
        (405, ProbeStatus.INCONCLUSIVE),
        (500, ProbeStatus.INCONCLUSIVE),
    ],
)
def test_the_probe_tells_auth_errors_from_inconclusive_answers(
    tmp_path: Path, status: int, outcome: ProbeStatus
) -> None:
    endpoint = FakeEndpoint(models_status=status)

    result = probe_provider("gateway", _config(tmp_path), network=endpoint.network)

    assert result.status is outcome
    assert result.http_status == status
    assert str(status) in result.detail


def test_the_probe_never_follows_a_redirect(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(redirect_to="https://elsewhere.example/v1/models")

    result = probe_provider("gateway", _config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.INCONCLUSIVE
    assert result.http_status == 307
    assert "redirect" in result.detail
    assert len(endpoint.requests) == 1


def test_the_probe_can_check_a_key_that_isnt_stored_yet(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()

    probe_provider(
        "gateway", _config(tmp_path, key=None), key="sk-typed-in-setup", network=endpoint.network
    )

    assert endpoint.authorizations() == ["Bearer sk-typed-in-setup"]


def test_the_probe_reports_an_unreachable_endpoint(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()
    endpoint.proxy.reachable = False

    result = probe_provider("gateway", _config(tmp_path), network=endpoint.network)

    assert result.status is ProbeStatus.UNREACHABLE
    assert "gateway.example" in result.detail


def test_the_probe_takes_the_llm_egress_proxy(tmp_path: Path) -> None:
    proxy = FakeProxy(lambda r: httpx.Response(200, json={"data": []}), protocol="socks5")

    result = probe_provider(
        "gateway", _config(tmp_path, GATEWAY + LEAD + TOR), network=proxy.sync_backend()
    )

    assert result.status is ProbeStatus.CONNECTED
    assert proxy.tunnels == [Tunnel(host="gateway.example", port=443, by_name=True)]


def test_the_probe_refuses_a_provider_it_cannot_use(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()

    missing_key = probe_provider("gateway", _config(tmp_path, key=None), network=endpoint.network)
    undefined = probe_provider("nowhere", _config(tmp_path), network=endpoint.network)

    assert missing_key.status is ProbeStatus.REFUSED
    assert "no API key" in missing_key.detail
    assert undefined.status is ProbeStatus.REFUSED
    assert "nowhere" in undefined.detail
    assert endpoint.requests == []


def test_the_probe_never_shows_the_key(tmp_path: Path) -> None:
    key = "sk-probe-secret-123456"
    endpoint = FakeEndpoint()
    endpoint.handle = lambda request: httpx.Response(  # type: ignore[method-assign]
        401, json={"error": {"message": f"bad key {key}"}}
    )
    endpoint.proxy.handler = endpoint.handle

    result = probe_provider("gateway", _config(tmp_path, key=key), network=endpoint.network)

    assert result.status is ProbeStatus.AUTH_REJECTED
    assert key not in result.detail


# Thinking


def test_thinking_asks_each_role_for_its_reasoning_effort(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        GATEWAY + LEAD + '[thinking]\nlead = "high"\n',
        project_toml='[thinking]\nspecialist = "low"\n',
        investigation_toml='[thinking]\nreport = "medium"\n',
    )
    endpoint = FakeEndpoint()

    for role in ("lead", "specialist", "report"):
        chat_model(role, config, network=endpoint.network).invoke("ping")

    assert [body["reasoning_effort"] for body in endpoint.bodies()] == ["high", "low", "medium"]


def test_thinking_off_sends_no_reasoning_settings(tmp_path: Path) -> None:
    config = _config(tmp_path, GATEWAY + LEAD + '[thinking]\nlead = "off"\n')
    endpoint = FakeEndpoint()

    chat_model("lead", config, network=endpoint.network).invoke("ping")
    chat_model("specialist", config, network=endpoint.network).invoke("ping")

    for body in endpoint.bodies():
        assert "reasoning_effort" not in body
        assert "reasoning" not in body
