"""What `vante doctor` found, section by section."""

from dataclasses import dataclass

from vante.doctor._checks import Check, Status


@dataclass(frozen=True, kw_only=True)
class Report:
    """Everything `vante doctor` found, section by section."""

    runtime: tuple[Check, ...]
    project: tuple[Check, ...]
    images: tuple[Check, ...]
    egress: tuple[Check, ...]
    leftovers: tuple[Check, ...]
    llm: tuple[Check, ...]
    adapters: tuple[Check, ...]
    specialists: tuple[Check, ...] = ()
    llm_connection: tuple[Check, ...] = ()
    """What probing each provider in use found; empty unless asked for (``--test-llm``)."""

    @property
    def ok(self) -> bool:
        """Whether everything selected can run."""
        return all(
            check.status is not Status.FAILED
            for check in (
                *self.runtime,
                *self.project,
                *self.images,
                *self.egress,
                *self.leftovers,
                *self.llm,
                *self.llm_connection,
                *self.adapters,
                *self.specialists,
            )
        )
