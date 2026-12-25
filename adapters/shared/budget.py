"""The run's time budget: what is left of it, and the clock it runs by."""

import time


class Clock:
    """The time a wrapper runs by. Tests replace it with one that only moves when told to."""

    def __call__(self) -> float:
        """Monotonic seconds."""
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class Budget:
    """`seconds` of `clock`'s time, counted from now."""

    def __init__(self, seconds: float, clock: Clock) -> None:
        self._clock = clock
        self._deadline = clock() + seconds

    def remaining(self) -> float:
        """The seconds left, zero or less once the budget has run out."""
        return self._deadline - self._clock()

    def at_most(self, seconds: float) -> "Budget":
        """A budget of `seconds` that ends with this one at the latest."""
        part = Budget(seconds, self._clock)
        part._deadline = min(self._deadline, part._deadline)
        return part

    def sleep(self, seconds: float) -> None:
        """Wait on the budget's clock. The caller checks that enough is left."""
        self._clock.sleep(seconds)
