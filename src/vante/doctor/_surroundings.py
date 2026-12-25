"""What a diagnosis is made for: the machine, and the config in effect on it."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpcore2

from vante.config import Config
from vante.container_runner import ContainerCli
from vante.tools import SettingSource


@dataclass(frozen=True, kw_only=True)
class Machine:
    """What this machine offers a run. The defaults are the real ones; tests pass fakes."""

    containers: ContainerCli
    network: httpcore2.AsyncNetworkBackend | None = None
    """The network proxies are checked over; `None` is the real one."""
    env: Mapping[str, str] | None = None
    """The process environment; `None` is the real one."""


@dataclass(frozen=True, kw_only=True)
class EffectiveConfig:
    """The config in effect somewhere, and where that is."""

    config: Config
    project: Path | None
    """The project whose config is part of it, `None` outside one."""
    source: SettingSource | None = None
    """Names the config layer that set a key, for messages."""
