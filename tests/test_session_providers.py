"""What a session tells the analyst about its providers (ADR-0028): the role models and their
egress at start, a warning when local and remote providers are mixed, endpoint details in
`/status`, a snapshot of the config taken at open, and what changed on resume.

Sessions run against the in-memory OpenAI-compatible endpoints of `provider_support`
and the assertions read the transcript and the requests the endpoints received.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import httpx2
import pytest
from fake_llm import ScriptedChatModel
from fake_provider import FakeEndpoint, Reply, Status
from langchain_core.messages import AIMessage
from provider_support import HOME, OTHER, Then, override_models, questions, reached, session

from vante import llm

pytestmark = pytest.mark.usefixtures("provider_environment", "acme")


async def test_session_start_shows_each_role_model_and_how_it_travels(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_models(project, specialist="other:big")

    out = await session(project, "/quit\n")

    assert "Models: home:small for lead, report · on this machine, direct" in out
    assert "        other:big for specialist · on this machine, direct · needs approval" in out
    assert "mixes local and remote" not in out
    assert endpoint.requests == []


GATEWAY = "https://gateway.example/v1"
DONE = "Worked for"
"""Shown once a turn, and its checkpoint, is complete; quitting earlier discards the turn."""


def add_gateway(tmp_path: Path) -> None:
    """Define a remote provider next to the two loopback ones."""
    config = tmp_path / "xdg" / "vante" / "config.toml"
    config.write_text(
        f'[providers.gateway]\nbase_url = "{GATEWAY}"\napi_key = "sk-gateway-secret"\n\n'
        + config.read_text()
    )


@pytest.mark.parametrize("role", ["specialist", "report"])
async def test_session_start_warns_when_local_and_remote_models_are_mixed(
    tmp_path: Path, project: Path, endpoint: FakeEndpoint, role: str
) -> None:
    add_gateway(tmp_path)
    override_models(project, **{role: "gateway:large"})

    out = await session(project, "/quit\n")

    assert f"gateway:large for {role} · remote, through the egress profile direct" in out
    assert (
        "This session mixes local and remote providers: evidence and conversation history sent "
        f"to gateway ({GATEWAY}) leave this machine."
    ) in out
    assert "sk-gateway-secret" not in out
    assert endpoint.requests == []


async def test_status_names_each_endpoint_its_route_and_approval(
    tmp_path: Path, project: Path, endpoint: FakeEndpoint
) -> None:
    add_gateway(tmp_path)
    override_models(project, specialist="other:big", report="gateway:large")

    out = await session(project, "/status\n/quit\n")

    status = out.split("› /status")[1]
    assert "Models:" in status
    assert "  home:small for lead" in status
    assert f"    {HOME} · on this machine, direct · trusted" in status
    assert "  other:big for specialist" in status
    assert f"    {OTHER} · on this machine, direct · needs approval" in status
    assert "  gateway:large for report" in status
    assert f"    {GATEWAY} · remote, through the egress profile direct · needs approval" in status
    assert "sk-gateway-secret" not in out


@dataclass
class ChangingEndpoint(FakeEndpoint):
    """Runs `change` while it receives the first chat completion, as an analyst editing their
    config mid-turn would."""

    change: Callable[[], None] | None = None

    @override
    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.change is not None and request.url.path.endswith("/chat/completions"):
            self.change()
            self.change = None
        return super().handle(request)


def global_config(tmp_path: Path) -> Path:
    return tmp_path / "xdg" / "vante" / "config.toml"


async def test_config_changes_wait_until_the_next_session(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = global_config(tmp_path)

    def switch_lead() -> None:
        config.write_text(config.read_text().replace('"home:small"', '"home:large"'))
        monkeypatch.setenv("VANTE_LLM__EGRESS", "nowhere")

    changing = ChangingEndpoint(
        replies=[Reply(text="First answer."), Reply(text="Second answer.")], change=switch_lead
    )
    changing.install(monkeypatch)

    out = await session(project, "First?\nSecond?\n", then=Then(after_reply="Second answer."))
    monkeypatch.delenv("VANTE_LLM__EGRESS")
    again = await session(project, "Third?\n", then=Then(after_reply=DONE))

    assert [body["model"] for body in changing.bodies()] == ["small", "small", "large"]
    assert "Models: home:small for lead" in out
    assert "Models: home:large for lead" in again


def messages_sent(body: dict[str, object]) -> list[tuple[str, str]]:
    """The (role, text) of each message in a chat completion request, system prompt left
    out."""
    messages = body["messages"]
    assert isinstance(messages, list)
    return [(m["role"], m.get("content") or "") for m in messages if m["role"] != "system"]


async def test_resuming_with_another_model_says_so_and_keeps_the_conversation(
    tmp_path: Path, project: Path, endpoint: FakeEndpoint
) -> None:
    endpoint.replies = [Reply(text="First answer."), Reply(text="Second answer.")]
    first = await session(project, "First?\n", then=Then(after_reply=DONE))
    config = global_config(tmp_path)
    config.write_text(config.read_text().replace('"home:small"', '"home:large"'))

    out = await session(project, "Second?\n", then=Then(after_reply=DONE))

    assert "this session continues it" not in first
    assert (
        "The conversation so far used home:small; this session continues it with home:large."
    ) in out
    assert out.index("continues it with") < out.index("› Second?")
    assert endpoint.bodies()[-1]["model"] == "large"
    assert messages_sent(endpoint.bodies()[-1]) == [
        ("user", "First?"),
        ("assistant", "First answer."),
        ("user", "Second?"),
    ]


async def test_resuming_with_the_same_model_says_nothing_about_models(
    project: Path, endpoint: FakeEndpoint
) -> None:
    endpoint.replies = [Reply(text="First answer."), Reply(text="Second answer.")]
    await session(project, "First?\n", then=Then(after_reply=DONE))

    out = await session(project, "Second?\n", then=Then(after_reply=DONE))

    assert "this session continues it" not in out
    assert len(messages_sent(endpoint.bodies()[-1])) == 3


async def test_resuming_on_an_unapproved_endpoint_asks_before_sending_the_conversation(
    project: Path, endpoint: FakeEndpoint
) -> None:
    endpoint.replies = [Reply(text="First answer."), Reply(text="Third answer.")]
    await session(project, "First?\n", then=Then(after_reply=DONE))
    override_models(project, lead="other:big")

    denied = await session(project, "Second?\n", "n")
    approved = await session(project, "Third?\n", "y", then=Then(after_reply=DONE))

    disclosure = (
        "The conversation so far used home:small; this session continues it with other:big. "
        f"Its history goes to other ({OTHER}) only once you approve that provider."
    )
    assert disclosure in denied
    assert denied.index(disclosure) < denied.index("would use a provider this project")
    assert questions(denied) == 1
    assert "nothing was sent to the provider 'other'" in denied
    assert questions(approved) == 1
    assert reached(endpoint) == {HOME, OTHER}
    assert len(endpoint.chat_requests()) == 2
    assert messages_sent(endpoint.bodies()[-1]) == [
        ("user", "First?"),
        ("assistant", "First answer."),
        ("user", "Third?"),
    ]


@pytest.mark.parametrize("code", [400, 422])
async def test_a_model_that_rejects_the_conversation_is_reported_and_the_history_kept(
    tmp_path: Path, project: Path, endpoint: FakeEndpoint, code: int
) -> None:
    endpoint.replies = [Reply(text="First answer."), Status(code), Reply(text="Third answer.")]
    await session(project, "First?\n", then=Then(after_reply=DONE))
    config = global_config(tmp_path)
    config.write_text(config.read_text().replace('"home:small"', '"home:large"'))

    out = await session(project, "Second?\n", then=Then(after_reply="Lead agent:"))
    again = await session(project, "Third?\n", then=Then(after_reply=DONE))

    assert (
        "vante kept the conversation held with home:small; if home:large can't continue it, "
        "set [models] lead back to home:small."
    ) in " ".join(out.split())
    assert "continues it with home:large" in again
    assert messages_sent(endpoint.bodies()[-1]) == [
        ("user", "First?"),
        ("assistant", "First answer."),
        ("user", "Third?"),
    ]


async def test_resume_discloses_that_the_same_model_now_answers_at_another_endpoint(
    tmp_path: Path, project: Path, endpoint: FakeEndpoint
) -> None:
    await session(project, "First?\n", then=Then(after_reply=DONE))
    moved = "http://localhost:8003/v1"
    config = global_config(tmp_path)
    config.write_text(config.read_text().replace(HOME, moved))
    endpoint.replies = [Reply(text="Second answer.")]

    out = await session(project, "/quit\n")

    assert (
        f"The conversation so far used home:small at {HOME}; this session continues it with "
        f"home:small at {moved}."
    ) in " ".join(out.split())


ANTHROPIC_ERA = "anthropic:claude-sonnet-4-5"


async def test_an_anthropic_era_conversation_continues_on_an_openai_compatible_endpoint(
    project: Path, endpoint: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before ADR-0028 the lead answered through Anthropic's own API: list content with
    # tool_use blocks next to the parsed tool calls.
    earlier = ScriptedChatModel(
        script=[
            AIMessage(
                content=[
                    {"type": "text", "text": "Looking up domains."},
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "find_entities",
                        "input": {"type": "domain"},
                    },
                ],
                tool_calls=[
                    {"name": "find_entities", "args": {"type": "domain"}, "id": "toolu_01"}
                ],
            ),
            "Found one domain.",
        ]
    )

    def anthropic_era(_role: object, _config: object, spec: str) -> Any:
        return earlier if spec == ANTHROPIC_ERA else None

    monkeypatch.setattr(llm, "test_chat_model", anthropic_era)
    monkeypatch.setenv("VANTE_MODELS__LEAD", ANTHROPIC_ERA)
    await session(project, "Which domains?\n", then=Then(after_reply=DONE))
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    endpoint.replies = [Reply(text="Still one domain.")]

    out = await session(project, "Anything new?\n", then=Then(after_reply=DONE))

    assert f"used {ANTHROPIC_ERA}; this session continues it with home:small." in out
    body = endpoint.bodies()[-1]
    sent = [m for m in body["messages"] if m["role"] != "system"]
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "user"]
    assert sent[1]["tool_calls"][0]["id"] == "toolu_01"
    assert sent[1]["tool_calls"][0]["function"]["name"] == "find_entities"
    assert sent[2]["tool_call_id"] == "toolu_01"
    assert "tool_use" not in str(body)
