"""What every container vante starts gets: ADR-0020's hardening, its limits and its lease.

Everything vante starts carries `vante.run=<token>` and a `vante.expires=<unix time>` lease,
which is past only once the run would have ended in any case.
"""

import os
import secrets
import time
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

from vante.adapters.base import AdapterManifest, Resources, RunnerError
from vante.config import Config

LEASE_MARGIN = 300
"""Seconds a run's lease outlasts its timeout: setup, the kill deadline and teardown."""

HELPER_RESOURCES = Resources(memory=64 * 2**20, cpus=0.5, pids=64, tmpfs_size=16 * 2**20)
"""The limits of vante's own small containers: the egress forwarder and the mount check."""


@dataclass(frozen=True, kw_only=True)
class Limits:
    """The limits a container adapter run gets: the manifest's, overridden by config."""

    resources: Resources
    timeout: timedelta


def effective_limits(manifest: AdapterManifest, config: Config) -> Limits:
    """The manifest's resources and timeout, each overridden by `[adapters.<name>.limits]`."""
    if manifest.resources is None:
        raise ValueError(f"{manifest.name} isn't a container adapter")
    defaults = Limits(resources=manifest.resources, timeout=manifest.timeout)
    return override_limits(manifest.name, defaults, config)


def override_limits(adapter: str, defaults: Limits, config: Config) -> Limits:
    """`defaults`, each overridden by `[adapters.<adapter>.limits]` where config sets it."""
    settings = config.adapters.get(adapter)
    if settings is None:
        return defaults
    overrides = settings.limits.model_dump(exclude_none=True)
    timeout = overrides.pop("timeout", defaults.timeout)
    return Limits(resources=replace(defaults.resources, **overrides), timeout=timeout)


def refuse_root(adapter: str | None = None, uid: int | None = None) -> None:
    """Refuse to run a container, the container adapter `adapter`'s if given, as root (UID 0).

    `uid` is the user vante runs as; `None` is the current process's.
    """
    if (os.getuid() if uid is None else uid) == 0:
        container = "a container" if adapter is None else f"the {adapter} container"
        raise RunnerError(
            f"vante won't run {container} as root (UID 0); run vante as your own user"
        )


@dataclass(frozen=True, kw_only=True)
class Host:
    """What every container vante starts for one run shares."""

    cli: str
    token: str
    user: str
    """`<uid>:<gid>`, the analyst's."""
    lease: int
    """The unix time after which anything left of the run is stale."""

    @classmethod
    def leased(cls, config: Config, seconds: float) -> "Host":
        """A new run by the current user whose containers should be done within
        `seconds`; the lease adds `LEASE_MARGIN` to that."""
        return cls(
            cli=config.container.cli,
            token=secrets.token_hex(8),
            user=f"{os.getuid()}:{os.getgid()}",
            lease=int(time.time() + seconds) + LEASE_MARGIN,
        )

    @property
    def container(self) -> str:
        """The name of the run's container."""
        return f"vante-{self.token}"

    @property
    def labels(self) -> list[str]:
        return ["--label", f"vante.run={self.token}", "--label", f"vante.expires={self.lease}"]

    def hardening(self, resources: Resources, *, user: str) -> list[str]:
        """ADR-0020's fixed hardening and the resource limits, `--read-only` to `--cpus`."""
        args = [
            "--read-only",
            "--tmpfs",
            # The container's own /tmp, on a tmpfs: not the host's temp directory.
            f"/tmp:rw,nosuid,nodev,size={resources.tmpfs_size}",  # noqa: S108
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            user,
        ]
        if Path(self.cli).name == "podman":
            args.append("--userns=keep-id")
        return [
            *args,
            "--pids-limit",
            str(resources.pids),
            "--memory",
            str(resources.memory),
            "--cpus",
            f"{resources.cpus:g}",
        ]
