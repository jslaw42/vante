"""The route LLM requests take, through proxies or directly, and that errors show no key."""

import json
import logging
from pathlib import Path
from typing import Any

import httpcore2
import httpx2
import openai
import pytest
from fake_provider import FakeEndpoint, Reply
from fake_proxy import FakeProxy, Tunnel
from langchain_openai import ChatOpenAI
from llm_support import GATEWAY, GATEWAY_URL, LEAD, TOR, llm_config, local_config

from vante.keys import store_provider_key
from vante.llm import LlmError, chat_model
from vante.redaction import process_redactor

# Transport


@pytest.mark.parametrize(
    "var", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]
)
def test_a_proxy_variable_refuses_a_direct_remote_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    monkeypatch.setenv(var, "http://proxy.example:3128")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", llm_config(tmp_path))

    assert var in str(excinfo.value)
    assert "direct" in str(excinfo.value)


def test_a_loopback_provider_ignores_proxy_variables_and_connects_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    endpoint = FakeEndpoint()

    chat_model("lead", local_config(tmp_path), network=endpoint.network).invoke("ping")

    assert endpoint.connects == [("localhost", 11434)]


@pytest.mark.parametrize("base_url", ["http://localhost:11434/v1", "http://127.0.0.1:8080/v1"])
async def test_a_loopback_provider_bypasses_the_llm_egress_proxy(
    tmp_path: Path, base_url: str
) -> None:
    config = llm_config(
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


def _ok(request: httpx2.Request) -> httpx2.Response:
    body = json.loads(request.content)
    return httpx2.Response(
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


async def test_a_remote_provider_goes_through_the_llm_egress_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Under a proxy llm.egress, environment proxy variables are ignored.
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-https.example:8080")
    monkeypatch.setenv("OPENAI_PROXY", "http://evil-openai.example:8080")
    proxy = FakeProxy(FakeEndpoint(replies=[Reply(text="ok")]).handle, protocol="socks5")
    caplog.set_level(logging.DEBUG)

    model = chat_model(
        "lead", llm_config(tmp_path, GATEWAY + LEAD + TOR), network=proxy.sync_backend()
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
    config = llm_config(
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
    config = llm_config(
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
        "lead", llm_config(tmp_path, GATEWAY + LEAD + TOR), network=proxy.sync_backend()
    )

    proxy.reachable = False
    with pytest.raises(openai.APIConnectionError):
        model.invoke("sync while down")
    with pytest.raises(openai.APIConnectionError):
        await model.ainvoke("async while down")

    assert set(proxy.tcp_connects) == {("127.0.0.1", 9050)}
    assert proxy.requests == []


def test_adapter_egress_leaves_llm_calls_direct(tmp_path: Path) -> None:
    config = llm_config(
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

    model = chat_model("lead", llm_config(tmp_path, GATEWAY + LEAD + toml))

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
        chat_model("lead", llm_config(tmp_path), network=FakeEndpoint().network)


# Redaction


def test_a_key_split_across_streamed_chunks_is_redacted(tmp_path: Path) -> None:
    store_provider_key("gateway", GATEWAY_URL, "sk-keychain-echoed-secret")
    endpoint = FakeEndpoint(
        replies=[Reply(text="", chunks=["your key is sk-keychain-", "echoed-", "secret, right?"])]
    )
    model = chat_model("lead", llm_config(tmp_path, key=None), network=endpoint.network)

    stream = process_redactor().text_stream()
    shown = "".join(stream.feed(str(chunk.content)) for chunk in model.stream("echo")) + (
        stream.flush()
    )

    assert "sk-keychain-echoed-secret" not in shown
    assert shown == "your key is [REDACTED:providers.gateway.api_key], right?"


def test_an_llm_error_never_shows_a_key(tmp_path: Path) -> None:
    key = "sk-gw-key-in-a-url-1234"
    url = f"socks5h://u:{key}@proxy.example:1080"
    config = llm_config(
        tmp_path,
        GATEWAY + LEAD + f'[llm]\negress = "corp"\n[egress.profiles.corp]\nurl = "{url}"\n',
    )
    proxy = FakeProxy(_ok, reachable=False, refusal=f"refused {key}")

    with pytest.raises(LlmError) as excinfo:
        chat_model("lead", config, network=proxy.sync_backend())

    assert key not in str(excinfo.value)
