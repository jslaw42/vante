"""What commands reach outside vante through: adapters, containers, the network, the terminal."""

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

import httpcore2
import httpx2
import typer

from vante.adapters.registry import Registry, bundled_registry
from vante.config import Config
from vante.container_runner import ContainerCli, DockerCli
from vante.specialists import bundled_specialists_dir


def _stdin_is_a_terminal() -> bool:
    return bool(sys.stdin.isatty())


def _stdin_and_stdout_are_terminals() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


@dataclass(frozen=True, kw_only=True)
class Dependencies:
    """What a command uses from its surroundings. The defaults are the real ones.

    A test passes its own as the context object: `runner.invoke(app, args, obj=Dependencies(...))`.
    """

    registry: Callable[[], Registry] = bundled_registry
    """Loads the adapters commands know: the ones this release ships. A command calls it only
    when it needs them, because loading fails on a broken manifest or images.lock."""
    specialists_dir: Path = field(default_factory=bundled_specialists_dir)
    """Where specialist definitions live: the built-ins this release ships."""
    containers: ContainerCli | None = None
    """The container CLI: `None`, the configured `container.cli`."""
    transport: httpx2.AsyncBaseTransport | None = None
    """The HTTP transport adapter runs use: `None`, the run's egress."""
    network: httpcore2.AsyncNetworkBackend | None = None
    """The network proxies are reached over from the host: `None`, the real one."""
    can_ask: Callable[[], bool] = _stdin_is_a_terminal
    """Whether someone at a terminal can answer questions."""
    can_run_session: Callable[[], bool] = _stdin_and_stdout_are_terminals
    """Whether a session can run here, which also draws on the terminal."""

    @classmethod
    def of(cls, ctx: typer.Context) -> Self:
        """The dependencies `ctx` or a parent carries, the real ones if none does."""
        return ctx.ensure_object(cls)

    def containers_for(self, config: Config) -> ContainerCli:
        """The container CLI to use under `config`."""
        return DockerCli(config.container.cli) if self.containers is None else self.containers
