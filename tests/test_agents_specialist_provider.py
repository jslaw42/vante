"""Specialists through vante's real HTTP transport: cut-off replies, usage and reasoning."""

import json
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_provider import FakeEndpoint, Reply
from fake_provider import ToolCall as ProviderToolCall
from fake_registry import FOUND_WWW, fixture_registry
from gateway_support import configure_gateway
from specialist_support import capabilities_for, create_running_lead

from vante.agents import observe_thinking
from vante.agents.checkpoints import open_checkpointer
from vante.agents.specialist import SpecialistOutcome, SpecialistRequest, run_specialist
from vante.config import load_config
from vante.project import CHECKPOINTS_NAME
from vante.runner import AdapterRunner
from vante.store import Lead, Store
from vante.store.models import UsageRecord

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(acme_project: Path) -> Path:
    return acme_project


async def _run_against(
    project: Path, endpoint: FakeEndpoint
) -> tuple[SpecialistOutcome, Lead, list[UsageRecord]]:
    reg = fixture_registry()
    containers = FakeContainerCli(stdout=FOUND_WWW)
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    caps = await capabilities_for("infra-mapper", config, reg, containers)
    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        lead = await create_running_lead(store)
        outcome = await run_specialist(
            SpecialistRequest(lead=lead, capabilities=caps, config=config),
            runner=AdapterRunner(
                project=project,
                store=store,
                registry=reg,
                containers=containers,
                transport=dns_transport(),
            ),
            checkpointer=checkpointer,
            llm_network=endpoint.network,
        )
        lead = await store.get_lead(lead.id)
        usage = await store.list_usage("acme")
    return outcome, lead, usage


FINISH = ProviderToolCall("finish", json.dumps({"report": "Done."}), id="call_finish")


@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "complete"])
async def test_a_tool_call_cut_off_at_the_output_limit_is_rejected_not_repaired(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, streaming: bool
) -> None:
    cut_off = ProviderToolCall("run_adapter", '{"name": "dns", "entity_ids": ["e1"', id="call_cut")
    endpoint = FakeEndpoint(
        replies=[
            Reply(text="", tool_calls=[cut_off], finish_reason="length"),
            Reply(text="", tool_calls=[FINISH]),
        ]
    )

    configure_gateway(monkeypatch, tmp_path, streaming=streaming)
    outcome, lead, usage = await _run_against(project, endpoint)

    assert outcome.report == "Done."
    assert lead.runs == ()  # the truncated call never ran
    [rejection] = [m for m in endpoint.bodies()[1]["messages"] if m["role"] == "tool"]
    assert rejection["tool_call_id"] == "call_cut"
    assert "not valid JSON" in rejection["content"]
    assert [bool(body.get("stream")) for body in endpoint.bodies()] == [streaming] * 2
    assert len(usage) == 2


@pytest.fixture
def streaming_gateway(
    session_environment: None,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The gateway, streaming its replies if the test's parameter says so. It replaces the lead
    model `session_environment` sets."""
    configure_gateway(monkeypatch, tmp_path, streaming=request.param)


@pytest.mark.parametrize(
    "streaming_gateway", [True, False], ids=["streamed", "complete"], indirect=True
)
@pytest.mark.parametrize(
    ("model", "usage", "expected"),
    [
        pytest.param(
            "big-model-2026-01",
            {"prompt_tokens": 7, "completion_tokens": 0, "total_tokens": 7},
            ("big-model-2026-01", 7, 0),
            id="reported",
        ),
        pytest.param("", {"prompt_tokens": 7}, (None, 7, None), id="partly-reported"),
        pytest.param("", None, (None, None, None), id="unreported"),
    ],
)
@pytest.mark.usefixtures("streaming_gateway")
async def test_usage_records_what_the_provider_reported_and_nothing_else(
    project: Path,
    model: str,
    usage: dict[str, int] | None,
    expected: tuple[str | None, int | None, int | None],
) -> None:
    endpoint = FakeEndpoint(replies=[Reply(text="", tool_calls=[FINISH], model=model, usage=usage)])

    outcome, _lead, rows = await _run_against(project, endpoint)

    assert outcome.report == "Done."
    [row] = rows
    assert row.model == "gateway:big-model"
    assert (row.returned_model, row.input_tokens, row.output_tokens) == expected


async def test_specialist_reasoning_is_shown_under_its_lead_and_left_out_of_checkpoints(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configure_gateway(monkeypatch, tmp_path)
    monkeypatch.setenv("VANTE_THINKING__SPECIALIST", "low")
    endpoint = FakeEndpoint(replies=[Reply(text="", reasoning=["checking"], tool_calls=[FINISH])])
    events: list[tuple[str, str | None]] = []

    with observe_thinking(lambda source, text, seconds: events.append((source, text))):
        outcome, lead, _ = await _run_against(project, endpoint)

    assert outcome.report == "Done."
    assert events == [(str(lead.id), "checking"), (str(lead.id), None)]
    assert endpoint.bodies()[0]["reasoning_effort"] == "low"
    assert b"checking" not in (project / CHECKPOINTS_NAME).read_bytes()
