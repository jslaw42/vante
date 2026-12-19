from datetime import UTC, datetime, timedelta

from vante.progress import Job, JobProgress, JobStep, format_job
from vante.schema import VanteId

START = datetime(2026, 12, 19, tzinfo=UTC)
L12 = VanteId.parse("l12")


def test_queued_job_row() -> None:
    assert format_job(Job(L12), START) == "l12 · queued"


def test_running_job_row_shows_the_latest_unfinished_step() -> None:
    job = Job(
        L12,
        "whois",
        ("example.com",),
        START,
        (
            JobStep("dns_lookup", START),
            JobStep("neighbors", START, finished_at=START),
        ),
    )
    assert format_job(job, START + timedelta(seconds=42)) == (
        "l12 whois · example.com · 42s · dns lookup"
    )


def test_job_row_between_steps_and_after_a_minute() -> None:
    job = Job(L12, "whois", ("example.com",), START, (JobStep("dns", START, finished_at=START),))
    assert format_job(job, START + timedelta(minutes=3, seconds=7)) == (
        "l12 whois · example.com · 3m 07s · running"
    )
    assert format_job(job, START + timedelta(hours=1, minutes=4)) == (
        "l12 whois · example.com · 1h 04m · running"
    )


def test_job_row_stays_on_one_line_and_counts_further_subjects() -> None:
    job = Job(VanteId.parse("l1"), "mapper", ("a\nb", "c", "d"), START)
    assert format_job(job, START) == "l1 mapper · a b +2 · 0s · running"


def test_job_progress_rows_and_listeners() -> None:
    progress = JobProgress()
    seen: list[tuple[str, ...]] = []

    def broken() -> None:
        raise RuntimeError("repaint failed")

    progress.subscribe(broken)
    unsubscribe = progress.subscribe(lambda: seen.append(progress.rows(START)))
    progress.queue(L12)
    unsubscribe()
    progress.remove(L12)

    assert seen == [("l12 · queued",)]
    assert progress.rows(START) == ()
