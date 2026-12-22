"""Reading recorded LLM token usage in the session: `/usage` and the usage line in `/status`."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_llm import ScriptedChatModel
from fake_terminal import PanelOutput
from test_session import environment, install_model, scripted_session, setup_project

from vante.project import new_investigation
from vante.schema import SubjectOutcomeRecord, VanteId
from vante.store import Actor, AdapterRun, Lead, Store

__all__ = ["environment"]

ENDPOINT = "https://gateway.example/v1"


async def record(
    project: Path,
    investigation: str,
    *,
    role: str = "lead",
    model: str = "gw:route-a",
    returned_model: str | None = None,
    endpoint: str | None = ENDPOINT,
    input_tokens: int | None,
    output_tokens: int | None,
    lead: VanteId | None = None,
) -> None:
    async with await Store.open(project) as store, store.write() as tx:
        await tx.record_usage(
            investigation,
            role=role,
            model=model,
            returned_model=returned_model,
            endpoint=endpoint,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            lead=lead,
        )


async def create_lead(project: Path, investigation: str) -> Lead:
    async with await Store.open(project) as store, store.write() as tx:
        return await tx.create_lead(
            investigation,
            specialist="infra-mapper",
            subjects=[(await store.seeds(investigation))[0].id],
            rationale="map",
            proposed_by=Actor.ANALYST,
        )


def table_rows(out: str) -> list[list[str]]:
    """The cells of every table row in `out`, header included."""
    return [
        [cell.strip() for cell in line.replace("┃", "│").split("│")]
        for line in out.splitlines()
        if "│" in line or "┃" in line
    ]


def row(out: str, label: str) -> list[str]:
    """The cells of the table row whose first cell is `label`."""
    for cells in table_rows(out):
        if cells[0] == label:
            return cells
    raise AssertionError(f"no row {label!r} in:\n{out}")


async def test_usage_totals_calls_and_tokens_by_role_for_this_investigation_only(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    await record(project, "acme", input_tokens=1200, output_tokens=300)
    await record(project, "acme", input_tokens=800, output_tokens=200)
    await record(project, "acme", role="specialist", input_tokens=50, output_tokens=0)
    await record(project, "beta", input_tokens=9999, output_tokens=9999)

    out = await scripted_session(project, "/usage\n")

    assert row(out, "lead")[1:] == ["2", "2,000", "500", "2,500"]
    assert row(out, "specialist")[1:] == ["1", "50", "0", "50"]
    assert row(out, "Total")[1:] == ["3", "2,050", "500", "2,550"]
    assert "9,999" not in out


async def test_usage_tells_reported_zeroes_from_partial_and_unknown_counts(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    await record(project, "acme", input_tokens=100, output_tokens=None)
    await record(project, "acme", input_tokens=None, output_tokens=40)
    await record(project, "acme", role="specialist", input_tokens=0, output_tokens=0)
    await record(project, "acme", role="report", input_tokens=None, output_tokens=None)

    out = await scripted_session(project, "/usage\n")

    assert row(out, "lead")[1:] == ["2", "100 (partial)", "40 (partial)", "140 (partial)"]
    assert row(out, "specialist")[1:] == ["1", "0", "0", "0"]
    assert row(out, "report")[1:] == ["1", "unknown", "unknown", "unknown"]
    assert row(out, "Total")[1:] == ["4", "100 (partial)", "40 (partial)", "140 (partial)"]
    assert "unknown: no call reported it (not zero)" in out


async def test_usage_without_records_says_so_and_rejects_extra_arguments(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)

    out = await scripted_session(project, "/usage\n/usage models extra\n")

    assert "No LLM usage recorded for this investigation." in out
    assert "Usage: /usage [models|adapters|<lead-id>]" in out


async def test_usage_models_separates_endpoint_configured_and_reported_model(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await record(project, "acme", returned_model="claude-x", input_tokens=10, output_tokens=5)
    await record(project, "acme", returned_model="claude-x", input_tokens=20, output_tokens=5)
    await record(project, "acme", returned_model="gpt-y", input_tokens=1, output_tokens=1)
    await record(
        project, "acme", endpoint="http://127.0.0.1:8080/v1", input_tokens=7, output_tokens=3
    )
    # A record from before vante stored endpoints.
    await record(project, "acme", endpoint=None, input_tokens=2, output_tokens=2)

    out = await scripted_session(project, "/usage models\n")

    cells = table_rows(out)
    assert cells[0] == ["Endpoint", "Model", "Reported model", "Calls", "Input", "Output", "Total"]
    assert ["http://127.0.0.1:8080/v1", "gw:route-a", "not reported", "1", "7", "3", "10"] in cells
    assert [ENDPOINT, "gw:route-a", "claude-x", "2", "30", "10", "40"] in cells
    assert [ENDPOINT, "gw:route-a", "gpt-y", "1", "1", "1", "2"] in cells
    assert ["unknown endpoint", "gw:route-a", "not reported", "1", "2", "2", "4"] in cells
    assert row(out, "Total")[3:] == ["5", "40", "16", "56"]


async def test_usage_for_one_lead_and_refuses_leads_of_other_investigations(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    mapped = await create_lead(project, "acme")
    idle = await create_lead(project, "acme")
    foreign = await create_lead(project, "beta")
    await record(project, "acme", input_tokens=1000, output_tokens=1000)
    await record(
        project, "acme", role="specialist", lead=mapped.id, input_tokens=300, output_tokens=None
    )
    await record(
        project, "beta", role="specialist", lead=foreign.id, input_tokens=5, output_tokens=5
    )

    out = await scripted_session(
        project, f"/usage {mapped.id}\n/usage {idle.id}\n/usage {foreign.id}\n/usage l99\n"
    )

    assert f"Usage for {mapped.id} · infra-mapper" in out
    assert row(out, "specialist")[1:] == ["1", "300", "unknown", "300 (partial)"]
    assert "lead" not in [cells[0] for cells in table_rows(out)]
    assert f"No LLM usage recorded for {idle.id}." in out
    assert f"{foreign.id} belongs to investigation 'beta'." in out
    assert "No lead l99." in out


async def test_status_shows_cumulative_usage_while_footer_counts_this_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["First answer."]))
    await scripted_session(project, "Hello\n", ("First answer.", ""))
    # An earlier call whose provider reported no usage.
    await record(project, "acme", input_tokens=None, output_tokens=None)

    install_model(monkeypatch, lambda *_: ScriptedChatModel(script=["Second answer."]))
    output = PanelOutput()
    # The answer shows before the turn records its usage, and commands don't wait for the turn,
    # so ask for /status only once the turn has finished.
    out = await scripted_session(
        project, "Again\n", ("Worked for", "/status\n"), ("LLM usage:", ""), output=output
    )

    assert "15 tokens" in output.text
    assert "30 tokens" not in output.text
    assert (
        "LLM usage: 3 calls · input 20 (partial) · output 10 (partial) · "
        "total 30 (partial) tokens · /usage for details"
    ) in out


async def test_usage_and_status_read_offline_without_a_lead_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await setup_project(tmp_path)
    await record(project, "acme", input_tokens=12, output_tokens=3)
    monkeypatch.delenv("VANTE_MODELS__LEAD")

    out = await scripted_session(project, "/usage\n/usage models\n/status\n")

    assert "no lead model" in out
    assert row(out, "lead")[1:] == ["1", "12", "3", "15"]
    assert [ENDPOINT, "gw:route-a", "not reported", "1", "12", "3", "15"] in table_rows(out)
    assert "LLM usage: 1 call · input 12 · output 3 · total 15 tokens" in out


async def record_run(
    project: Path,
    investigation: str,
    adapter: str,
    subjects: list[str],
    *,
    failed: tuple[str, ...] = (),
    rate_limited: tuple[str, ...] = (),
    incomplete: tuple[str, ...] = (),
) -> None:
    started = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    outcomes = tuple(
        SubjectOutcomeRecord(subject=VanteId.parse(subject), status=status)
        for status, ids in (("failed", failed), ("rate_limited", rate_limited))
        for subject in ids
    ) + tuple(
        SubjectOutcomeRecord(subject=VanteId.parse(subject), status="incomplete", total=137)
        for subject in incomplete
    )
    async with await Store.open(project) as store, store.write() as tx:
        await tx.record_evidence(
            AdapterRun(
                investigation=investigation,
                adapter=adapter,
                adapter_version="1.0",
                contract_version="1.2",
                image_digest=None,
                command=f"{adapter} on {', '.join(subjects)}",
                started_at=started,
                ended_at=started,
                egress="direct",
                endpoint=None,
                exit_status=0,
                outcomes=outcomes,
                subjects=tuple(VanteId.parse(subject) for subject in subjects),
            )
        )


async def test_usage_adapters_counts_runs_subjects_failures_and_rate_limits_per_adapter(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    await record_run(project, "acme", "gleif", ["e1", "e3"], rate_limited=("e3",))
    await record_run(project, "acme", "gleif", ["e3"], rate_limited=("e3",))
    await record_run(project, "acme", "gleif", ["e4"], failed=("e4",))
    await record_run(project, "acme", "dns", ["e1"], incomplete=("e1",))
    await record_run(project, "beta", "dns", ["e2"], failed=("e2",))

    out = await scripted_session(project, "/usage adapters\n")

    cells = table_rows(out)
    assert cells[0] == ["Adapter", "Runs", "Subjects", "Failed", "Rate limited"]
    assert row(out, "dns")[1:] == ["1", "1", "0", "0"]
    assert row(out, "gleif")[1:] == ["3", "3", "1", "1"]
    assert "Runs that failed as a whole" in out


async def test_usage_adapters_marks_subjects_of_runs_recorded_before_they_were_kept(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    await record_run(project, "acme", "dns", ["e1"])
    await record_run(project, "acme", "dns", [], rate_limited=("e2",))

    out = await scripted_session(project, "/usage adapters\n")

    assert row(out, "dns")[1:] == ["2", "2 (partial)", "0", "1"]
    assert "partial: some runs were recorded before vante kept their subjects" in out


async def test_usage_adapters_without_runs_says_so_even_with_llm_usage(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    await record(project, "acme", input_tokens=1, output_tokens=1)

    out = await scripted_session(project, "/usage adapters\n/usage adapters extra\n")

    assert "No adapter runs recorded for this investigation." in out
    assert "Usage: /usage [models|adapters|<lead-id>]" in out
