"""A fake LLM provider: the real chat model vante builds, over a transport that answers locally.

pytest never touches the network. `FakeProvider.install` wraps `vante.llm.chat_model`, so key
resolution and client construction stay real, and swaps the built Anthropic clients' transport
for an `httpx2.MockTransport` that records every request and answers with `status`.
"""

from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel

from vante import llm
from vante.config import Config, ModelRole

_ERRORS = {
    401: ("authentication_error", "invalid x-api-key"),
    403: ("permission_error", "Your API key does not have permission to use the specified model."),
    404: ("not_found_error", "model: claude-sonnet-5-5"),
    429: ("rate_limit_error", "Number of request tokens has exceeded your per-minute rate limit"),
    529: ("overloaded_error", "Overloaded"),
}
"""The error type and message Anthropic's API answers each status with; others are 500's."""


@dataclass
class FakeProvider:
    """Answers Anthropic API requests: `status` 200 accepts the key, anything else is the error
    Anthropic answers with that status."""

    status: int = 200
    requests: list[httpx2.Request] = field(default_factory=list)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.status == 200:
            return httpx2.Response(200, json={"input_tokens": 9})
        error_type, message = _ERRORS.get(self.status, ("api_error", "Internal server error"))
        return httpx2.Response(
            self.status,
            json={"type": "error", "error": {"type": error_type, "message": message}},
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = llm.chat_model
        transport = httpx2.MockTransport(self.handle)

        def with_fake_transport(
            role: ModelRole | str, config: Config, **kwargs: Any
        ) -> BaseChatModel:
            model = real(role, config, **kwargs)
            assert isinstance(model, ChatAnthropic)
            model._client._client._transport = transport
            model._async_client._client._transport = transport
            return model

        monkeypatch.setattr(llm, "chat_model", with_fake_transport)

    def api_keys(self) -> list[str]:
        """The API key each request carried."""
        return [
            request.headers.get("x-api-key")
            or request.headers.get("authorization", "").removeprefix("Bearer ")
            for request in self.requests
        ]
