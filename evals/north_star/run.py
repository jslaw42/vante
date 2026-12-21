"""One eval run, start to finish: check the paths, run the scenario, score it, write the report."""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from evals.north_star.drive import (
    INVESTIGATION,
    EvalError,
    EvalRun,
    World,
    create_project,
    drive,
)
from evals.north_star.ground_truth import load_ground_truth
from evals.north_star.observation import Observation
from evals.north_star.report import RunInfo, write_reports
from evals.north_star.score import Scorecard, score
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


async def run_eval(
    ground_truth: Path,
    project: Path,
    *,
    score_only: bool = False,
    max_rounds: int = 50,
    time_limit: float | None = None,
    world: World | None = None,
    repository: Path = REPOSITORY,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> EvalResult:
    """Run the north-star scenario in a new `project` and score it against `ground_truth`.

    With `score_only`, score an earlier run's project again without running anything.
    Refuses a ground truth or project inside `repository`: both hold the test persona.
    """
    ground_truth, project = ground_truth.resolve(), project.resolve()
    for path, what in ((ground_truth, "ground truth"), (project, "project")):
        if path.is_relative_to(repository.resolve()):
            raise EvalError(f"keep the {what} outside the repository: {path} is inside it")
    truth = load_ground_truth(ground_truth)
    started = datetime.now(UTC)
    if score_only:
        if find_project(project) != project:
            raise EvalError(f"{project} isn't an eval project")
        run = EvalRun(stopped="scored again without running")
    else:
        await create_project(project, truth, world)
        log(f"Created {project} with the investigation {INVESTIGATION!r}.")
        run = await drive(
            project, truth, world=world, max_rounds=max_rounds, time_limit=time_limit, log=log
        )
    config = load_config(project_dir=project)
    async with await Store.open(project) as store:
        seen = await Observation.read(store, INVESTIGATION)
    card = score(truth, seen, run.reasons)
    info = RunInfo(
        ground_truth=str(ground_truth),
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
