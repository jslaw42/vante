"""Settings of the container CLI and the limits of adapter runs (ADR-0020)."""

import re
from datetime import timedelta
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field, PositiveInt, field_validator

from vante.config._base import Section, parse_json_list

EXTRA_ARGS_ALLOWED = ("--runtime", "--platform", "--security-opt", "--ulimit", "--label")
"""The ``docker run`` flags `ContainerSettings.extra_args` accepts: none can weaken the hardening
(ADR-0020). Each is spelled ``--flag value`` or ``--flag=value``."""


def _check_extra_arg_value(flag: str, value: str) -> None:
    if flag == "--security-opt":
        kind, _, profile = value.partition("=")
        if kind not in ("seccomp", "apparmor") or not profile or profile == "unconfined":
            raise ValueError(
                f"--security-opt {value} is not allowed; only a seccomp=<profile> or "
                "apparmor=<profile> other than unconfined can be added"
            )
    if flag == "--label" and value.startswith("vante."):
        raise ValueError(f"--label {value} is not allowed; vante.* labels are vante's own")


class ContainerSettings(Section):
    """How vante calls the container CLI to run container adapters (ADR-0020)."""

    cli: str = Field(default="docker", min_length=1)
    extra_args: tuple[str, ...] = ()
    """Flags added to every ``docker run``, limited to `EXTRA_ARGS_ALLOWED`."""

    @field_validator("extra_args", mode="before")
    @classmethod
    def _read_json_list(cls, value: object) -> object:
        return parse_json_list(value)

    @field_validator("extra_args")
    @classmethod
    def _allow_only_harmless_flags(cls, args: tuple[str, ...]) -> tuple[str, ...]:
        remaining = list(args)
        while remaining:
            flag, has_value, value = remaining.pop(0).partition("=")
            if flag not in EXTRA_ARGS_ALLOWED:
                allowed = ", ".join(EXTRA_ARGS_ALLOWED)
                raise ValueError(f"{flag} is not allowed; extra_args accepts only {allowed}")
            if not has_value:
                value = remaining.pop(0) if remaining else ""
                has_value = not value.startswith("-")
            if not value or not has_value:
                raise ValueError(f"{flag} needs a value")
            _check_extra_arg_value(flag, value)
        return args

    @property
    def platform(self) -> str | None:
        """The ``--platform`` `extra_args` gives container runs, which their image must be
        pulled for; `None` for the host's own."""
        platform = None
        remaining = list(self.extra_args)
        while remaining:
            flag, has_value, value = remaining.pop(0).partition("=")
            if not has_value:
                value = remaining.pop(0) if remaining else ""
            if flag == "--platform":
                platform = value
        return platform


_BYTE_SIZE = re.compile(r"([0-9]+(?:\.[0-9]+)?)([kmg])", re.IGNORECASE)

_UNITS = {"k": 2**10, "m": 2**20, "g": 2**30}


def _byte_size(value: object) -> object:
    """``512m`` or ``1.5g`` as a whole number of bytes, which both ``--memory`` and tmpfs take."""
    # A bare number is refused too: without a unit it's ambiguous, and Docker reads it as bytes.
    match = _BYTE_SIZE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("must be a size with a unit of k, m or g, such as 512m or 1.5g")
    size = int(float(match[1]) * _UNITS[match[2].lower()])
    if size <= 0:
        # Docker reads a zero memory or tmpfs size as "no limit".
        raise ValueError("must be larger than zero")
    return size


ByteSize = Annotated[int, BeforeValidator(_byte_size), Field(gt=0)]
"""A size written with a unit (``512m``, ``1.5g``), held as a whole number of bytes.

Container adapter manifests and config limits share it (ADR-0020)."""

Cpus = Annotated[float, Field(gt=0, allow_inf_nan=False)]
"""A number of CPUs for ``docker run --cpus``: positive and finite."""

MAX_TIMEOUT = timedelta(days=1)


def _seconds(value: object) -> object:
    """A plain number of seconds, also as the string a `VANTE_*` variable gives."""
    if isinstance(value, str):
        try:
            return timedelta(seconds=float(value))
        except (ValueError, OverflowError):
            return value
    return value


def _positive(value: timedelta) -> timedelta:
    if value <= timedelta(0):
        raise ValueError("must be longer than zero")
    if value > MAX_TIMEOUT:
        raise ValueError("must be at most a day")
    return value


Seconds = Annotated[timedelta, BeforeValidator(_seconds), AfterValidator(_positive)]
"""A positive duration of at most a day, written as a number of seconds (``30``, ``1.5``)."""


class AdapterLimits(Section):
    """Resource limits for one adapter's runs. A limit left unset keeps the manifest's default."""

    memory: ByteSize | None = None
    cpus: Cpus | None = None
    pids: PositiveInt | None = None
    tmpfs_size: ByteSize | None = None
    timeout: Seconds | None = None


class AdapterSettings(Section):
    """Settings for one adapter, under ``[adapters.<name>]``."""

    limits: AdapterLimits = AdapterLimits()
