"""Cumulative usage from the store, without an LLM or prices (ADR-0030).

LLM token usage comes from recorded usage records. A provider may leave a count out. Such a
count is unknown, never zero, so every sum says whether some or all of the calls behind it
went unreported.

Adapter usage comes from the adapter runs' evidence: how often each adapter ran, on which
subjects, and which subjects it reported failed or rate limited. vante limits neither; paid
services are limited in their own dashboards.
"""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from typing import override

from vante.config import ModelRole
from vante.schema import SubjectStatus, VanteId
from vante.store import AdapterRun, UsageRecord

UNKNOWN_ENDPOINT = "unknown endpoint"
"""How `by_model` labels historical records that don't say which endpoint they went to."""

NOT_REPORTED = "not reported"
"""How `by_model` labels calls whose provider reported no model."""

PARTIAL_NOTE = (
    "partial: some calls didn't report this count · unknown: no call reported it (not zero)"
)

PARTIAL_SUBJECTS_NOTE = "partial: some runs were recorded before vante kept their subjects"


@dataclass(frozen=True, slots=True)
class Tokens:
    """A sum of token counts that remembers whether any call left its count unreported."""

    count: int = 0
    """The sum of the counts that were reported."""
    reported: bool = False
    """Whether at least one call reported a count."""
    missing: bool = False
    """Whether at least one call didn't report its count."""

    @classmethod
    def of(cls, value: int | None) -> "Tokens":
        """One call's count, `None` when its provider didn't report it."""
        if value is None:
            return cls(missing=True)
        return cls(count=value, reported=True)

    def __add__(self, other: "Tokens") -> "Tokens":
        return Tokens(
            count=self.count + other.count,
            reported=self.reported or other.reported,
            missing=self.missing or other.missing,
        )

    @property
    def unknown(self) -> bool:
        """No call behind this sum reported a count."""
        return self.missing and not self.reported

    @property
    def partial(self) -> bool:
        """Some calls behind this sum reported a count and some didn't."""
        return self.missing and self.reported

    @override
    def __str__(self) -> str:
        if self.unknown:
            return "unknown"
        if self.partial:
            return f"{self.count:,} (partial)"
        return f"{self.count:,}"


@dataclass(frozen=True, slots=True)
class UsageTotals:
    """Calls and input, output and total tokens over a set of usage records."""

    calls: int = 0
    input: Tokens = Tokens()
    output: Tokens = Tokens()

    @property
    def total(self) -> Tokens:
        return self.input + self.output

    def __add__(self, other: "UsageTotals") -> "UsageTotals":
        return UsageTotals(
            calls=self.calls + other.calls,
            input=self.input + other.input,
            output=self.output + other.output,
        )

    @property
    def partial(self) -> bool:
        return self.total.missing


@dataclass(frozen=True, slots=True)
class ModelKey:
    """Where calls went: the endpoint, the configured model and the model the provider reported."""

    endpoint: str
    model: str
    reported_model: str


def totals(records: Iterable[UsageRecord]) -> UsageTotals:
    """The totals over all `records`."""
    result = UsageTotals()
    for record in records:
        result += UsageTotals(
            calls=1, input=Tokens.of(record.input_tokens), output=Tokens.of(record.output_tokens)
        )
    return result


def by_role(records: Iterable[UsageRecord]) -> list[tuple[str, UsageTotals]]:
    """Totals per role: lead, specialist and report first, then any other role by name."""
    order = {role.value: index for index, role in enumerate(ModelRole)}
    groups = _group(records, lambda record: record.role)
    return sorted(groups.items(), key=lambda item: (order.get(item[0], len(order)), item[0]))


def by_model(records: Iterable[UsageRecord]) -> list[tuple[ModelKey, UsageTotals]]:
    """Totals per endpoint, configured model and reported model, sorted by those three."""
    groups = _group(
        records,
        lambda record: ModelKey(
            endpoint=record.endpoint or UNKNOWN_ENDPOINT,
            model=record.model,
            reported_model=record.returned_model or NOT_REPORTED,
        ),
    )
    return sorted(
        groups.items(), key=lambda item: (item[0].endpoint, item[0].model, item[0].reported_model)
    )


def _group[K: Hashable](
    records: Iterable[UsageRecord], key: Callable[[UsageRecord], K]
) -> dict[K, UsageTotals]:
    groups: dict[K, list[UsageRecord]] = {}
    for record in records:
        groups.setdefault(key(record), []).append(record)
    return {name: totals(group) for name, group in groups.items()}


@dataclass(frozen=True, slots=True)
class AdapterUsage:
    """One adapter's runs in an investigation and the subjects they were about.

    Each subject counts once, however many runs it was in. A subject an adapter reported
    failed or rate limited counts as such even if a later run completed it. A run that failed
    as a whole stored no evidence, so it isn't counted.
    """

    runs: int = 0
    subjects: frozenset[VanteId] = frozenset()
    failed: frozenset[VanteId] = frozenset()
    rate_limited: frozenset[VanteId] = frozenset()
    subjects_unknown: bool = False
    """Whether some runs were recorded before vante kept their subjects."""

    @property
    def subjects_label(self) -> str:
        """The subject count, marked `(partial)` when some runs' subjects are unknown."""
        count = f"{len(self.subjects):,}"
        return f"{count} (partial)" if self.subjects_unknown else count

    def with_run(self, run: AdapterRun) -> "AdapterUsage":
        """This usage with one more of the adapter's runs counted."""

        def reported(status: SubjectStatus) -> frozenset[VanteId]:
            return frozenset(o.subject for o in run.outcomes if o.status == status)

        return AdapterUsage(
            runs=self.runs + 1,
            subjects=self.subjects.union(run.subjects),
            failed=self.failed | reported("failed"),
            rate_limited=self.rate_limited | reported("rate_limited"),
            subjects_unknown=self.subjects_unknown or not run.subjects,
        )


def by_adapter(runs: Iterable[AdapterRun]) -> list[tuple[str, AdapterUsage]]:
    """Usage per adapter, sorted by the adapter's name."""
    usage: dict[str, AdapterUsage] = {}
    for run in runs:
        usage[run.adapter] = usage.get(run.adapter, AdapterUsage()).with_run(run)
    return sorted(usage.items())
