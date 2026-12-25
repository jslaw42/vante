"""The LLM seam: OpenAI-compatible providers, requests, retries and reasoning effort."""

import os
from pathlib import Path

import openai
import pytest
from fake_provider import FakeEndpoint, Hang, Reply, Status, ToolCall
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from llm_support import GATEWAY, GATEWAY_KEY, LEAD, llm_config, local_config

from vante.config import Config
from vante.llm import chat_model


@tool
def lookup(domain: str) -> str:
    """Look up a domain."""
    return domain


# Requests and responses


@pytest.mark.parametrize("streaming", [True, False])
async def test_a_chat_model_speaks_chat_completions_to_the_configured_api_path(
    tmp_path: Path, streaming: bool
) -> None:
    config = llm_config(tmp_path, GATEWAY + f"streaming = {str(streaming).lower()}\n" + LEAD)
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


def test_a_loopback_provider_without_auth_sends_no_authorization_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-placeholder")
    endpoint = FakeEndpoint()

    chat_model("lead", local_config(tmp_path), network=endpoint.network).invoke("ping")

    assert [str(r.url) for r in endpoint.requests] == ["http://localhost:11434/v1/chat/completions"]
    assert endpoint.authorizations() == [None]
    assert endpoint.bodies()[0]["model"] == "qwen3:32b"


@pytest.mark.parametrize("streaming", [True, False])
async def test_native_tool_calls_are_assembled_before_the_model_returns(
    tmp_path: Path, streaming: bool
) -> None:
    config = llm_config(tmp_path, GATEWAY + f"streaming = {str(streaming).lower()}\n" + LEAD)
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

    chat_model(
        "lead", llm_config(tmp_path), model=f"gateway:{name}", network=endpoint.network
    ).invoke("ping")

    assert [r.url.path for r in endpoint.requests] == ["/api/v1/chat/completions"]


def test_the_sdk_never_retries_on_its_own(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(chat_status=500)
    model = chat_model("lead", llm_config(tmp_path), network=endpoint.network)

    with pytest.raises(openai.InternalServerError):
        model.invoke("ping")

    assert len(endpoint.requests) == 1


async def test_redirects_are_never_followed(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(redirect_to="https://elsewhere.example/v1/chat/completions")
    model = chat_model("lead", llm_config(tmp_path), network=endpoint.network)

    with pytest.raises(openai.APIStatusError):
        model.invoke("ping")
    with pytest.raises(openai.APIStatusError):
        await model.ainvoke("ping")

    assert {r.url.host for r in endpoint.requests} == {"gateway.example"}
    assert len(endpoint.requests) == 2


# Retries: at most two, only for clearly transient failures, never after a response began

STREAMING = pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "complete"])


def streaming_config(tmp_path: Path, streaming: bool) -> Config:
    return llm_config(tmp_path, GATEWAY + f"streaming = {str(streaming).lower()}\n" + LEAD)


@STREAMING
async def test_a_rate_limited_request_is_retried_at_most_twice(
    tmp_path: Path, streaming: bool
) -> None:
    recovers = FakeEndpoint(replies=[Status(429), Status(429), Reply(text="pong")])
    gives_up = FakeEndpoint(replies=[Status(429)])
    config = streaming_config(tmp_path, streaming)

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
        "lead", streaming_config(tmp_path, streaming), network=endpoint.network
    ).ainvoke("ping")

    assert reply.content == "pong"
    assert endpoint.connects == [("gateway.example", 443)] * 3
    assert len(endpoint.chat_requests()) == 1


async def test_a_provider_that_stays_unreachable_fails_after_two_retries(tmp_path: Path) -> None:
    endpoint = FakeEndpoint()
    endpoint.proxy.refusals = 3

    with pytest.raises(openai.APIConnectionError):
        await chat_model("lead", llm_config(tmp_path), network=endpoint.network).ainvoke("ping")

    assert endpoint.connects == [("gateway.example", 443)] * 3
    assert endpoint.chat_requests() == []


@STREAMING
async def test_a_request_without_an_answer_is_never_sent_again(
    tmp_path: Path, streaming: bool
) -> None:
    endpoint = FakeEndpoint(replies=[Hang(), Reply(text="pong")])

    with pytest.raises(openai.APITimeoutError):
        await chat_model(
            "lead", streaming_config(tmp_path, streaming), network=endpoint.network
        ).ainvoke("ping")

    assert len(endpoint.chat_requests()) == 1


@STREAMING
async def test_a_response_that_breaks_off_is_never_sent_again(
    tmp_path: Path, streaming: bool
) -> None:
    # Three events of a streamed answer: the role, then "p" and "o" of "pong".
    endpoint = FakeEndpoint(replies=[Reply(text="pong", drop_after=3)])
    model = chat_model("lead", streaming_config(tmp_path, streaming), network=endpoint.network)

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
        await chat_model("lead", llm_config(tmp_path), network=endpoint.network).ainvoke("ping")

    assert len(endpoint.chat_requests()) == 1


async def test_a_rate_limit_asking_for_a_long_wait_fails_at_once(tmp_path: Path) -> None:
    patient = FakeEndpoint(replies=[Status(429, retry_after="0"), Reply(text="pong")])
    impatient = FakeEndpoint(replies=[Status(429, retry_after="3600"), Reply(text="pong")])

    reply = await chat_model("lead", llm_config(tmp_path), network=patient.network).ainvoke("ping")
    with pytest.raises(openai.RateLimitError):
        await chat_model("lead", llm_config(tmp_path), network=impatient.network).ainvoke("ping")

    assert reply.content == "pong"
    assert len(patient.chat_requests()) == 2
    assert len(impatient.chat_requests()) == 1


def test_synchronous_requests_follow_the_same_retry_policy(tmp_path: Path) -> None:
    endpoint = FakeEndpoint(replies=[Status(429), Status(503), Status(429), Reply(text="pong")])

    with pytest.raises(openai.RateLimitError):
        chat_model("lead", llm_config(tmp_path), network=endpoint.network).invoke("ping")

    assert len(endpoint.chat_requests()) == 3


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

    model = chat_model("lead", llm_config(tmp_path), network=endpoint.network)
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


# Thinking


def test_thinking_asks_each_role_for_its_reasoning_effort(tmp_path: Path) -> None:
    config = llm_config(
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
    config = llm_config(tmp_path, GATEWAY + LEAD + '[thinking]\nlead = "off"\n')
    endpoint = FakeEndpoint()

    chat_model("lead", config, network=endpoint.network).invoke("ping")
    chat_model("specialist", config, network=endpoint.network).invoke("ping")

    for body in endpoint.bodies():
        assert "reasoning_effort" not in body
        assert "reasoning" not in body
