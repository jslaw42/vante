"""Telemetry and tracing kill-switch (ADR-0010).

vante sends no telemetry of its own and forces LangSmith/LangChain tracing off at process
start, before anything imports LangChain, unless ``tracing.langsmith`` is enabled in vante's
own config.

Every ``LANGSMITH_*`` and ``LANGCHAIN_*`` variable is stripped from the process environment
when tracing is off: LangSmith reads both namespaces for tracing flags, API keys, endpoints,
gateway routing and OpenTelemetry export, and legacy ``LANGCHAIN_TRACING`` /
``LANGCHAIN_HANDLER`` variables would otherwise trigger errors inside LangChain's callback
manager.
"""

import os
import sys
from collections.abc import MutableMapping

from vante.config import ConfigError, load_config

_STRIPPED_PREFIXES = ("LANGSMITH_", "LANGCHAIN_")
_TRACING_FLAGS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2")


def configure_tracing(
    *, enabled: bool = False, env: MutableMapping[str, str] | None = None
) -> None:
    """Configure LangSmith/LangChain tracing in `env` from vante's `tracing.langsmith` flag.

    When `enabled` is false, strips every ``LANGSMITH_*`` and ``LANGCHAIN_*`` variable and
    forces the tracing flags to ``"false"``. When `enabled` is true, sets the tracing flags
    to ``"true"`` and preserves the analyst's ``LANGSMITH_*`` credentials and endpoint.

    `env` defaults to `os.environ`. Does not import LangChain or LangSmith; if
    ``langsmith.utils`` is already loaded, clears its cached environment lookups so the
    change takes effect immediately.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    if enabled:
        for flag in _TRACING_FLAGS:
            target[flag] = "true"
    else:
        for key in [k for k in target if k.startswith(_STRIPPED_PREFIXES)]:
            del target[key]
        for flag in _TRACING_FLAGS:
            target[flag] = "false"
    if target is os.environ:
        _clear_langsmith_env_cache()


def apply_process_tracing(env: MutableMapping[str, str] | None = None) -> None:
    """Apply `tracing.langsmith` from the global config and ``VANTE_*`` environment.

    Called at CLI process start before anything imports LangChain. If the config can't be
    loaded yet, fails closed with tracing off and lets the command report the `ConfigError`.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    try:
        enabled = load_config(env=target).tracing.langsmith
    except ConfigError:
        enabled = False
    configure_tracing(enabled=enabled, env=target)


def _clear_langsmith_env_cache() -> None:
    utils = sys.modules.get("langsmith.utils")
    if utils is None:
        return
    get_env_var = getattr(utils, "get_env_var", None)
    cache_clear = getattr(get_env_var, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
