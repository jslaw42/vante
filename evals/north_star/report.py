"""The eval's result as JSON and Markdown in the project directory, so runs can be compared."""

import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from evals.north_star.score import Coverage, ReportEntry, Scorecard, Status

REPORT_STEM = "north-star"


@dataclass(frozen=True, slots=True)
class RunInfo:
    """How the scored run went: when, with what, and why it stopped."""

    ground_truth: str
    started_at: datetime
    finished_at: datetime
    models: tuple[str, ...] = ()
    """Each model and the roles that called it, as the session resolved them."""
    policy: str = ""
    max_depth: int | None = None
    rounds: int = 0
    """How many times the oracle analyst decided what was waiting."""
    stopped: str = ""
    """Why the run ended."""


def write_reports(project: Path, card: Scorecard, run: RunInfo) -> tuple[Path, Path]:
    """Write `card` as `north-star-<time>.json` and `.md` into `project`; return both paths.

    A report already written at the same second is kept: the new one gets a suffix.
    """
    stem = f"{REPORT_STEM}-{run.finished_at:%Y%m%dT%H%M%SZ}"
    json_path, markdown_path = project / f"{stem}.json", project / f"{stem}.md"
    suffix = 1
    while json_path.exists() or markdown_path.exists():
        suffix += 1
        json_path, markdown_path = (project / f"{stem}-{suffix}{ext}" for ext in (".json", ".md"))
    json_path.write_text(
        json.dumps(as_json(card, run), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    markdown_path.write_text(as_markdown(card, run), encoding="utf-8")
    return json_path, markdown_path


def as_json(card: Scorecard, run: RunInfo) -> dict[str, Any]:
    """The run and its scorecard as JSON-ready data."""
    data = asdict(card)
    data["summary"] = {key: dict(counts) for key, counts in card.summary.items()}
    info = asdict(run)
    info["started_at"] = run.started_at.isoformat()
    info["finished_at"] = run.finished_at.isoformat()
    return {"run": info, **json.loads(json.dumps(data, default=str))}


def as_markdown(card: Scorecard, run: RunInfo) -> str:
    """The run and its scorecard as a Markdown report."""
    lines = [
        f"# North-star eval: {card.investigation}",
        "",
        f"- Ground truth: `{run.ground_truth}`",
        f"- Ran from {run.started_at:%Y-%m-%d %H:%M:%S %Z} to {run.finished_at:%H:%M:%S %Z}"
        f" in {run.rounds} oracle rounds; stopped: {run.stopped or 'n/a'}",
        f"- Auto-approve policy {run.policy or 'n/a'}, depth cap {run.max_depth}",
        *(f"- Model: {model}" for model in run.models),
        "",
        "## Summary",
        "",
        "Required ground truth by status:",
        "",
        *_table(
            ["", *(s.value for s in Status)],
            [
                [name.capitalize(), *(str(counts[s.value]) for s in Status)]
                for name, counts in card.summary.items()
            ],
        ),
        "",
        f"False facts: {len(card.false_facts)} · false claims: {len(card.false_claims)} · "
        f"false merges: {len(card.false_merges)} · oracle decisions: {len(card.decisions)}",
        "",
        "## Entities",
        "",
        *_coverage("Entity", card.entities),
        "",
        "## Relations",
        "",
        *_coverage("Relation", card.relations),
        "",
        "## False facts",
        "",
        *_entries(card.false_facts, ["Relation", "As named", ""]),
        "",
        "## False claims",
        "",
        *_entries(card.false_claims, ["Claim", "Asserts", "Status"]),
        "",
        "## False merges",
        "",
        *_entries(card.false_merges, ["ID", "Entity", "Why"]),
        "",
        "## Oracle decisions",
        "",
        *_entries(card.decisions, ["Subject", "Decision", "Reason"]),
        "",
        "## Leads by state",
        "",
        *_table(["State", "Leads"], [[state, str(n)] for state, n in card.leads.items()]),
        "",
        "## Adapters",
        "",
        *_table(
            ["Adapter", "Runs", "Subjects", "Failed", "Rate limited"],
            [
                [
                    a.adapter,
                    str(a.runs),
                    str(a.subjects),
                    _list(a.failed),
                    _list(a.rate_limited),
                ]
                for a in card.adapters
            ],
        ),
        "",
        "## Adapter call errors",
        "",
        *_entries(card.adapter_errors, ["Lead", "Adapter", "Error"]),
        "",
        "## Tokens by role",
        "",
        *_table(
            ["Role", "Calls", "Input", "Output", "Total"],
            [
                [
                    t.role,
                    str(t.calls),
                    *(_tokens(n, partial=t.partial) for n in (t.input, t.output, t.total)),
                ]
                for t in card.tokens
            ],
        ),
    ]
    return "\n".join(lines) + "\n"


def _coverage(label: str, coverage: Sequence[Coverage]) -> list[str]:
    rows = [
        [c.ref, c.status.value + ("" if c.required else " (optional)"), _list(c.found)]
        for c in coverage
    ]
    return _table([label, "Status", "Found as"], rows)


def _entries(entries: Sequence[ReportEntry], header: list[str]) -> list[str]:
    return _table(header, [[f.id, f.text, f.detail] for f in entries])


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    body = [_row(row) for row in rows]
    if not body:
        return ["None."]
    return [_row(header), _row(["---"] * len(header)), *body]


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in cells) + " |"


def _list(items: Sequence[str]) -> str:
    return ", ".join(items)


def _tokens(count: int | None, *, partial: bool) -> str:
    if count is None:
        return "unknown"
    return f"{count:,}" + (" (partial)" if partial else "")
