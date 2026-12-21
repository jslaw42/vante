from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from vante.progress import JobProgress, format_elapsed, track_step
from vante.schema import Scope, VanteId
from vante.store import Actor, Lead, LeadState

START = datetime(2026, 12, 19, tzinfo=UTC)
L12 = VanteId.parse("l12")


@pytest.mark.parametrize(
    ("elapsed", "text"),
    [
        (timedelta(seconds=42), "42s"),
        (timedelta(minutes=3, seconds=7), "3m 07s"),
        (timedelta(hours=1, minutes=4), "1h 04m"),
    ],
)
def test_elapsed_time_is_compact(elapsed: timedelta, text: str) -> None:
    assert format_elapsed(START, START + elapsed) == text


LEAD = Lead(
    id=L12,
    investigation="acme",
    specialist="infra-mapper",
    subjects=(),
    rationale="Map the seed domain",
    scope=Scope.PASSIVE,
    proposed_by=Actor.ANALYST,
    depth=0,
    state=LeadState.APPROVED,
    created_at=START,
    updated_at=START,
)
DONE = replace(LEAD, state=LeadState.DONE, started_at=START, finished_at=START)


def test_queued_job_can_be_described_before_it_starts() -> None:
    progress = JobProgress()
    progress.describe(LEAD, ())
    assert progress.jobs() == ()

    progress.queue(L12)
    progress.describe(LEAD, ())

    (job,) = progress.jobs()
    assert (job.specialist, job.rationale) == ("infra-mapper", "Map the seed domain")
    assert job.started_at is None


def test_finished_job_stays_recent_until_the_lead_agent_reported_on_it() -> None:
    progress = JobProgress()
    progress.queue(L12)
    with progress.running(replace(LEAD, started_at=START), ()), track_step("dns_lookup"):
        pass
    progress.finish(DONE, proposals=2, claims=1)
    # The dispatcher untracks the task afterwards.
    progress.remove(L12)

    assert progress.jobs() == ()
    assert progress.job(L12) is None
    (job,) = progress.tracked()
    assert (job.finished_at, job.error, job.proposals, job.claims) == (START, None, 2, 1)
    assert [step.name for step in job.steps] == ["dns_lookup"]

    progress.reported(progress.finished((L12,)))
    assert progress.tracked() == ()


def test_report_on_an_earlier_attempt_keeps_the_retried_job() -> None:
    progress = JobProgress()
    progress.queue(L12)
    progress.finish(replace(DONE, state=LeadState.FAILED, error="no adapters"))
    assert progress.tracked()[0].error == "no adapters"

    reported = progress.finished((L12,))

    progress.queue(L12)
    progress.reported(reported)
    assert [job.lead_id for job in progress.jobs()] == [L12]

    later = START + timedelta(minutes=1)
    progress.finish(replace(DONE, state=LeadState.FAILED, finished_at=later, error="again"))
    progress.reported(reported)
    assert [job.error for job in progress.tracked()] == ["again"]


def test_listeners_follow_changes_and_a_broken_one_is_harmless() -> None:
    progress = JobProgress()
    seen: list[int] = []

    def broken() -> None:
        raise RuntimeError("repaint failed")

    progress.subscribe(broken)
    unsubscribe = progress.subscribe(lambda: seen.append(len(progress.jobs())))
    progress.queue(L12)
    unsubscribe()
    progress.remove(L12)

    assert seen == [1]
    assert progress.tracked() == ()
