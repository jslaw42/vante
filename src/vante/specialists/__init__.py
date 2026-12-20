"""Declarative specialists and their runtime capabilities (ADR-0024)."""

from vante.specialists.capabilities import (
    AdapterCapability,
    AdapterState,
    SessionPulls,
    SpecialistCapabilities,
    specialist_capabilities,
    specialist_scope,
)
from vante.specialists.definition import (
    DEFAULT_MAX_STEPS,
    Specialist,
    SpecialistError,
    UnknownSpecialistError,
    bundled_specialists,
    bundled_specialists_dir,
    load_specialists,
    read_specialist_file,
)

__all__ = [
    "DEFAULT_MAX_STEPS",
    "AdapterCapability",
    "AdapterState",
    "SessionPulls",
    "Specialist",
    "SpecialistCapabilities",
    "SpecialistError",
    "UnknownSpecialistError",
    "bundled_specialists",
    "bundled_specialists_dir",
    "load_specialists",
    "read_specialist_file",
    "specialist_capabilities",
    "specialist_scope",
]
