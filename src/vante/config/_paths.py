"""Where vante keeps its own files on the analyst's machine."""

import os
from collections.abc import Mapping
from pathlib import Path


def _xdg_dir(env: Mapping[str, str] | None, variable: str, fallback: str) -> Path:
    if env is None:
        env = os.environ
    xdg = Path(env.get(variable, ""))
    if not xdg.is_absolute():  # the XDG spec says to ignore an unset, empty or relative value
        home = env.get("HOME", "")
        xdg = (Path(home) if home else Path.home()) / fallback
    return xdg / "vante"


def user_cache_dir(env: Mapping[str, str] | None = None) -> Path:
    """vante's user cache directory, ``$XDG_CACHE_HOME/vante`` (``~/.cache/vante``), for
    public data that can be fetched again, such as RDAP bootstrap files; `env` defaults to the
    process environment."""
    return _xdg_dir(env, "XDG_CACHE_HOME", ".cache")


def user_state_dir(env: Mapping[str, str] | None = None) -> Path:
    """vante's user-local state directory, ``$XDG_STATE_HOME/vante`` (``~/.local/state/vante``),
    for what belongs to the analyst and not to a project, such as provider approvals; `env`
    defaults to the process environment."""
    return _xdg_dir(env, "XDG_STATE_HOME", ".local/state")


def global_config_path(env: Mapping[str, str] | None = None) -> Path:
    """The global config file, ``$XDG_CONFIG_HOME/vante/config.toml``; `env` defaults to the
    process environment."""
    return _xdg_dir(env, "XDG_CONFIG_HOME", ".config") / "config.toml"
