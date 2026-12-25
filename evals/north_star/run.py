"""One eval run, start to finish: check the paths, run the scenario, score it, write the report."""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from langchain_core.messages import AIMessage, ToolMessage

from evals.north_star.drive import (
    INVESTIGATION,
    EvalError,
    EvalRun,
    RunLimits,
    create_project,
    drive,
)
from evals.north_star.ground_truth import GroundTruth, load_ground_truth
from evals.north_star.observation import Observation
from evals.north_star.report import RunInfo, write_reports
from evals.north_star.score import ReportEntry, Scorecard, score
from vante.agents import Surroundings, open_checkpointer, thread_id
from vante.config import load_config
from vante.project import find_project
from vante.store import Store

REPOSITORY = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class EvalResult:
    """The scorecard of a run and where its reports were written."""

    scorecard: Scorecard
    json: Path
    markdown: Path


class EvalPaths:
    """Where a run reads the ground truth and keeps its project.

    Refuses either inside `repository`: both hold the test persona.
    """

    def __init__(self, ground_truth: Path, project: Path, *, repository: Path = REPOSITORY) -> None:
        self.ground_truth = ground_truth.resolve()
        self.project = project.resolve()
        for path, what in ((self.ground_truth, "ground truth"), (self.project, "project")):
            if path.is_relative_to(repository.resolve()):
                raise EvalError(f"keep the {what} outside the repository: {path} is inside it")


async def run_eval(
    paths: EvalPaths,
    *,
    limits: RunLimits | None = None,
    world: Surroundings | None = None,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> EvalResult:
    """Run the north-star scenario in a new project and score it against the ground truth."""
    truth = load_ground_truth(paths.ground_truth)
    started = datetime.now(UTC)
    await create_project(paths.project, truth, world)
    log(f"Created {paths.project} with the investigation {INVESTIGATION!r}.")
    limits = RunLimits() if limits is None else limits
    run = await drive(paths.project, truth, limits=limits, world=world, log=log)
    return await _score_run(paths, truth, run, started)


async def score_again(paths: EvalPaths) -> EvalResult:
    """Score an earlier run's project again without running anything."""
    truth = load_ground_truth(paths.ground_truth)
    started = datetime.now(UTC)
    if find_project(paths.project) != paths.project:
        raise EvalError(f"{paths.project} isn't an eval project")
    run = EvalRun(stopped="scored again without running")
    return await _score_run(paths, truth, run, started)


async def _score_run(
    paths: EvalPaths, truth: GroundTruth, run: EvalRun, started: datetime
) -> EvalResult:
    """Score what the project holds after `run` and write the reports into it."""
    project = paths.project
    config = load_config(project_dir=project)
    async with await Store.open(project) as store:
        seen = await Observation.read(store, INVESTIGATION)
    card = score(truth, seen, run.reasons)
    card = replace(card, adapter_errors=await _adapter_errors(project, seen))
    info = RunInfo(
        ground_truth=str(paths.ground_truth),
        started_at=started,
        finished_at=datetime.now(UTC),
        models=run.models,
        policy=config.auto_approve.value,
        max_depth=config.blackboard.max_depth,
        rounds=run.rounds,
        stopped=run.stopped,
    )
    json_path, markdown_path = write_reports(project, card, info)
    return EvalResult(card, json_path, markdown_path)


async def _adapter_errors(project: Path, seen: Observation) -> tuple[ReportEntry, ...]:
    """Failed calls leave no adapter evidence. Read the redacted specialist tool replies."""
    errors: list[ReportEntry] = []
    async with open_checkpointer(project) as saver:
        for lead in seen.leads:
            checkpoint = await saver.aget({"configurable": {"thread_id": thread_id(lead.id)}})
            if checkpoint is None:
                continue
            calls: dict[str, str] = {}
            for message in checkpoint["channel_values"].get("messages", []):
                if isinstance(message, AIMessage):
                    for call in message.tool_calls:
                        if call["name"] == "run_adapter" and call["id"]:
                            calls[call["id"]] = str(call["args"].get("name", "unknown"))
                elif isinstance(message, ToolMessage) and message.tool_call_id in calls:
                    name = calls.pop(message.tool_call_id)
                    detail = _failure(message)
                    if detail is not None:
                        errors.append(ReportEntry(str(lead.id), name, detail))
    return tuple(errors)


def _failure(message: ToolMessage) -> str | None:
    if message.status == "error":
        return str(message.content)
    # A non-batch call can succeed for some subjects before a later run fails.
    if isinstance(message.content, str):
        try:
            payload = json.loads(message.content)
        except ValueError:
            return None
        failed = payload.get("failed") if isinstance(payload, dict) else None
        if isinstance(failed, dict) and "error" in failed:
            return str(failed["error"])
    return None
