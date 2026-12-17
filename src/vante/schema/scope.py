"""Collection scope: whether an adapter or lead is passive or active (ADR-0001)."""

from enum import StrEnum


class Scope(StrEnum):
    """Whether work only queries third-party sources or touches the subject's systems."""

    PASSIVE = "passive"
    ACTIVE = "active"
