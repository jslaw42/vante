"""Which agent tab is open while jobs come and go."""

from vante.progress import Job, JobProgress


class TabSelection:
    """The open tab: a job's, or the lead agent's while `job` is `None`."""

    def __init__(self, progress: JobProgress) -> None:
        self._progress = progress
        self.job: Job | None = None
        self._position = 0

    def refresh(self) -> list[Job]:
        """Bring the open job up to date and return the jobs with a tab.

        A finished job stays open after the lead agent reported on it, until the analyst leaves
        it. One that ended early goes back to the lead agent.
        """
        jobs = list(self._progress.tracked())
        if self.job is not None:
            current = next((j for j in jobs if j.lead_id == self.job.lead_id), None)
            if current is not None:
                self.job = current
                self._position = jobs.index(current)
            elif self.job.finished_at is not None:
                jobs.insert(self._position, self.job)
            else:
                self.job = None
        return jobs

    def switch(self, step: int) -> None:
        """Open the tab `step` places to the right, or to the left when negative."""
        tabs = [None, *self.refresh()]
        self.job = tabs[(tabs.index(self.job) + step) % len(tabs)]

    def close(self) -> None:
        """Return to the lead agent's transcript."""
        self.job = None
