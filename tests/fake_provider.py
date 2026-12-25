"""A fake OpenAI Chat Completions compatible endpoint, in memory.

pytest never touches the network. `FakeEndpoint` answers ``POST <base>/chat/completions``
(complete or streamed, text or native tool calls) and ``GET <base>/models`` the way the
OpenAI API documents them, and records every request it receives. It sits below vante's real
HTTP transport: `network` is an `httpcore2.NetworkBackend` that every TCP connection opens to,
so key resolution, headers, redirects and the direct-or-proxied route all stay real.

`install` makes every chat model and probe that is built without an explicit ``network``
connect here, which is what CLI tests need.

Each chat completion request takes the next answer from the endpoint's script: a `Reply`, an
HTTP error (`Status`) or no answer at all (`Hang`). A `Reply` can also break off part-way
(`Reply.drop_after`), and the proxy can refuse the next connections (``proxy.refusals``), so
tests can count the attempts a client makes.
"""

import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpcore2
import httpx2
import pytest
from fake_proxy import FAILURE, FakeProxy

from vante import llm_transport


@dataclass(frozen=True)
class ToolCall:
    """A native tool call the fake model makes."""

    name: str
    arguments: str
    """The arguments as the model spells them: a JSON object, or something malformed."""
    id: str = "call_1"


@dataclass(frozen=True)
class Reply:
    """One assistant turn the fake model answers a chat completion with."""

    text: str = "ok"
    tool_calls: Sequence[ToolCall] = ()
    chunks: Sequence[str] | None = None
    """How a streamed answer splits `text`; one chunk per character when `None`."""
    reasoning: Sequence[str] = ()
    """Reasoning text the model shows before its answer, one streamed delta per item and
    joined in a complete answer; none when empty."""
    reasoning_field: str = "reasoning_content"
    """Where the endpoint puts reasoning: ``reasoning_content`` (DeepSeek, older vLLM) or
    ``reasoning`` (OpenRouter, newer vLLM, Ollama). Neither is part of the OpenAI API."""
    model: str | None = None
    """The model the endpoint says answered; the requested one when `None`, none at all when
    empty."""
    usage: dict[str, int] | None = field(
        default_factory=lambda: {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    )
    """The token usage the endpoint reports, or `None` for an endpoint that reports none."""
    finish_reason: str | None = None
    """Why the answer ends, ``length`` for a model that hit its output limit; ``tool_calls``
    or ``stop`` when `None`."""
    drop_after: int | None = None
    """Close the connection after this many server-sent events of a streamed answer (half
    the body of a complete one), before the answer is complete; `None` sends it all."""


@dataclass(frozen=True)
class Status:
    """An HTTP error the endpoint answers one chat completion with."""

    code: int
    retry_after: str | None = None
    """The Retry-After header it sends, if any."""


@dataclass(frozen=True)
class Hang:
    """The endpoint receives one chat completion request and never answers it."""


type Answer = Reply | Status | Hang


@dataclass
class FakeEndpoint:
    """An OpenAI-compatible server: answers chat completions with `replies` in turn (the last
    one again once they run out) and lists models.

    A non-200 `chat_status` or `models_status` answers that route with the OpenAI error body
    for that status; `redirect_to` answers every request with a redirect there instead.
    """

    replies: Sequence[Answer] = field(default_factory=lambda: [Reply()])
    chat_status: int = 200
    models_status: int = 200
    redirect_to: str | None = None
    requests: list[httpx2.Request] = field(default_factory=list)
    proxy: FakeProxy = field(init=False)

    def __post_init__(self) -> None:
        self.proxy = FakeProxy(self.handle, protocol="direct")

    @property
    def network(self) -> httpcore2.NetworkBackend:
        """The network to pass as `chat_model(..., network=...)`: every connection reaches this
        endpoint directly."""
        return self.proxy.sync_backend()

    @property
    def connects(self) -> list[tuple[str, int]]:
        """Every TCP connection opened: (host, port)."""
        return self.proxy.tcp_connects

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make every chat model and probe built without a ``network`` connect here."""
        monkeypatch.setattr(llm_transport, "test_network", lambda: self.network)

    def chat_requests(self) -> list[httpx2.Request]:
        return [r for r in self.requests if r.url.path.endswith("/chat/completions")]

    def bodies(self) -> list[dict[str, Any]]:
        """The JSON body of each chat completion request."""
        return [json.loads(r.content) for r in self.chat_requests()]

    def authorizations(self) -> list[str | None]:
        """The Authorization header of each request, `None` where there was none."""
        return [r.headers.get("authorization") for r in self.requests]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.redirect_to is not None:
            return httpx2.Response(307, headers={"location": self.redirect_to})
        if request.method == "GET" and request.url.path.endswith("/models"):
            return self._list_models()
        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            return self._answer_chat(request)
        return _error(404)

    def _list_models(self) -> httpx2.Response:
        if self.models_status != 200:
            return _error(self.models_status)
        return httpx2.Response(
            200, json={"object": "list", "data": [{"id": "fake-model", "object": "model"}]}
        )

    def _answer_chat(self, request: httpx2.Request) -> httpx2.Response:
        """Answer `request`, the one recorded last, with the next reply."""
        if self.chat_status != 200:
            return _error(self.chat_status)
        body = json.loads(request.content)
        count = len(self.chat_requests())
        reply = self.replies[min(count - 1, len(self.replies) - 1)]
        if isinstance(reply, Status):
            return _error(reply.code, retry_after=reply.retry_after)
        if isinstance(reply, Hang):
            return httpx2.Response(200, extensions={FAILURE: "hang"})
        return _streamed(body, reply) if body.get("stream") else _complete(body, reply)


def _streamed(body: dict[str, Any], reply: Reply) -> httpx2.Response:
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    events = list(_sse(body["model"], reply, include_usage=include_usage))
    headers = {"content-type": "text/event-stream"}
    if reply.drop_after is not None:
        sent = "".join(events[: reply.drop_after])
        return httpx2.Response(200, headers=headers, content=sent, extensions={FAILURE: "drop"})
    return httpx2.Response(200, headers=headers, content="".join(events))


def _complete(body: dict[str, Any], reply: Reply) -> httpx2.Response:
    completion = json.dumps(_completion(body["model"], reply)).encode()
    headers = {"content-type": "application/json"}
    if reply.drop_after is not None:
        sent = completion[: len(completion) // 2]
        return httpx2.Response(200, headers=headers, content=sent, extensions={FAILURE: "drop"})
    return httpx2.Response(200, headers=headers, content=completion)


_ERRORS = {
    400: ("invalid_request_error", "This model's maximum context length is 8192 tokens."),
    401: ("invalid_api_key", "Incorrect API key provided."),
    403: ("permission_denied", "You are not allowed to use this model."),
    404: ("not_found", "Not found."),
    429: ("rate_limit_exceeded", "Rate limit reached."),
    500: ("server_error", "The server had an error while processing your request."),
    503: ("overloaded", "The server is overloaded. Please try again later."),
}


def _error(status: int, *, retry_after: str | None = None) -> httpx2.Response:
    code, message = _ERRORS.get(status, ("server_error", "Something went wrong."))
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return httpx2.Response(
        status,
        headers=headers,
        json={"error": {"message": message, "type": code, "param": None, "code": code}},
    )


def _finish_reason(reply: Reply) -> str:
    if reply.finish_reason is not None:
        return reply.finish_reason
    return "tool_calls" if reply.tool_calls else "stop"


def _completion(model: str, reply: Reply) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": reply.text or None}
    if reply.reasoning:
        message[reply.reasoning_field] = "".join(reply.reasoning)
    if reply.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in reply.tool_calls
        ]
    completion: dict[str, Any] = {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "created": 0,
        "model": _answered(model, reply),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _finish_reason(reply),
            }
        ],
    }
    if reply.usage is not None:
        completion["usage"] = reply.usage
    if completion["model"] is None:
        del completion["model"]
    return completion


def _answered(model: str, reply: Reply) -> str | None:
    if reply.model is None:
        return model
    return reply.model or None


def _sse(model: str, reply: Reply, *, include_usage: bool) -> Iterator[str]:
    answered = _answered(model, reply)

    def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
        data: dict[str, Any] = {
            "id": "chatcmpl-fake",
            "object": "chat.completion.chunk",
            "created": 0,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if answered is not None:
            data["model"] = answered
        return f"data: {json.dumps(data)}\n\n"

    yield chunk({"role": "assistant", "content": ""})
    for thought in reply.reasoning:
        yield chunk({reply.reasoning_field: thought})
    pieces = list(reply.chunks) if reply.chunks is not None else list(reply.text)
    for piece in pieces:
        yield chunk({"content": piece})
    for index, call in enumerate(reply.tool_calls):
        half = len(call.arguments) // 2
        # A streamed tool call arrives in pieces that the client assembles.
        yield chunk(
            {
                "tool_calls": [
                    {
                        "index": index,
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments[:half]},
                    }
                ]
            }
        )
        yield chunk(
            {"tool_calls": [{"index": index, "function": {"arguments": call.arguments[half:]}}]}
        )
    yield chunk({}, _finish_reason(reply))
    if include_usage and reply.usage is not None:
        usage: dict[str, Any] = {
            "id": "chatcmpl-fake",
            "object": "chat.completion.chunk",
            "created": 0,
            "choices": [],
            "usage": reply.usage,
        }
        if answered is not None:
            usage["model"] = answered
        yield f"data: {json.dumps(usage)}\n\n"
    yield "data: [DONE]\n\n"
