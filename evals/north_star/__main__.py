"""`uv run python -m evals.north_star --ground-truth <path> --project <dir>` (evals/README.md)."""

import argparse
import asyncio
import sys
from pathlib import Path

from vante.telemetry import apply_process_tracing


def main(argv: list[str] | None = None) -> int:
    apply_process_tracing()
    from evals.north_star.drive import EvalError, RunLimits
    from evals.north_star.ground_truth import GroundTruthError
    from evals.north_star.run import EvalPaths, EvalResult, run_eval, score_again
    from vante.config import ConfigError
    from vante.project import ProjectError
    from vante.specialists import SpecialistError
    from vante.store import StoreError

    parser = argparse.ArgumentParser(
        prog="python -m evals.north_star",
        description="Run the north-star scenario against the test persona and score it.",
    )
    parser.add_argument(
        "--ground-truth",
        type=Path,
        required=True,
        help="the test persona's ground truth (TOML), outside the repository",
    )
    parser.add_argument(
        "--project",
        type=Path,
        required=True,
        help="a new directory for the eval project; the reports are written into it",
    )
    parser.add_argument(
        "--max-rounds",
        type=int,
        default=RunLimits().rounds,
        help="stop after the oracle analyst has decided this many times (default: 50)",
    )
    parser.add_argument(
        "--time-limit",
        type=float,
        default=None,
        metavar="MINUTES",
        help="stop deciding after this many minutes and cancel running leads",
    )
    parser.add_argument(
        "--score-only",
        action="store_true",
        help="score an earlier run's project again without running anything",
    )
    args = parser.parse_args(argv)

    async def evaluate() -> EvalResult:
        paths = EvalPaths(args.ground_truth, args.project)
        if args.score_only:
            return await score_again(paths)
        seconds = None if args.time_limit is None else args.time_limit * 60
        return await run_eval(paths, limits=RunLimits(args.max_rounds, seconds))

    try:
        result = asyncio.run(evaluate())
    except (EvalError, GroundTruthError, ProjectError, ConfigError, SpecialistError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except StoreError as error:
        print(f"error: the project's store: {error}", file=sys.stderr)
        return 1
    summary = result.scorecard.summary
    for name, counts in summary.items():
        print(f"{name}: " + ", ".join(f"{n} {status}" for status, n in counts.items()))
    print(f"Wrote {result.json} and {result.markdown}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
