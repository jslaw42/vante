"""The config settings a container adapter's manifest declares it receives (ADR-0020).

An adapter can declare keys of its own config section only: `[fetch_page]` for `fetch-page`. They
travel on stdin, so a manifest can't declare one typed as a secret, or as a URL, which can carry
credentials. Only plain values are allowed. The check goes by type, so it relies on `vante.config`
giving every secret one of those types (ADR-0014).
"""

from collections.abc import Sequence

from pydantic import BaseModel, JsonValue

from vante.adapters.base import AdapterManifest
from vante.config import Config

TIMEOUT_SETTING = "timeout_seconds"
"""The setting every container adapter gets from the runner, so none can declare it."""

_PLAIN_TYPES = (bool, int, float, str)


def adapter_settings(manifest: AdapterManifest, config: Config) -> dict[str, JsonValue]:
    """The settings `manifest` declares, by name, with their values in the effective config.

    `load_registry` has already refused a bad declaration. It is checked again because this is
    the last step before stdin; `ValueError` then.
    """
    if problems := settings_problems(manifest.name, manifest.settings, type(config)):
        raise ValueError(f"{manifest.name}: {'; '.join(problems)}")
    section = getattr(config, _section(manifest.name), None)
    return {name: getattr(section, name) for name in manifest.settings}


def settings_problems(
    adapter: str, settings: Sequence[str], config: type[Config] = Config
) -> list[str]:
    """Why `adapter` can't receive each of `settings` it can't, naming the setting."""
    section = _section(adapter)
    field = config.model_fields.get(section)
    model = None if field is None else field.annotation
    fields = model.model_fields if isinstance(model, type) and issubclass(model, BaseModel) else {}
    problems: list[str] = []
    for name in settings:
        if name == TIMEOUT_SETTING:
            problems.append(f"settings: {name!r} is the runner's own; every adapter gets it")
        elif name not in fields:
            problems.append(f"settings: the config has no {section}.{name}")
        elif fields[name].annotation not in _PLAIN_TYPES:
            problems.append(
                f"settings: {section}.{name} isn't a plain string, number or boolean; "
                "only those can travel on stdin"
            )
    return problems


def _section(adapter: str) -> str:
    return adapter.replace("-", "_")
