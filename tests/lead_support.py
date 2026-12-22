"""The setup tests give the lead agent's turns in the investigation `acme`."""

from collections.abc import Sequence
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver

from vante.agents import TurnSetup
from vante.config import Config
from vante.specialists import SpecialistCapabilities
from vante.store import Store


def turn_setup(
    store: Store,
    checkpointer: BaseCheckpointSaver[Any],
    config: Config,
    capabilities: Sequence[SpecialistCapabilities],
    **options: Any,
) -> TurnSetup:
    """A `TurnSetup` for `acme`; `options` are its fields that have defaults."""
    return TurnSetup(
        store=store,
        investigation="acme",
        capabilities=capabilities,
        config=config,
        checkpointer=checkpointer,
        **options,
    )
