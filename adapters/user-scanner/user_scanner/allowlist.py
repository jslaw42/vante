"""The module allowlist: the user-scanner modules the wrapper runs, and what vante keeps of them."""

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from adapters.shared.contract import WrapperError

_MODULE = re.compile(r"[a-z0-9_]+")
_PLATFORM = re.compile(r"[a-z0-9][a-z0-9._-]*")
_ATTRIBUTE = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class Module:
    """One module on the module allowlist: the platform it checks and what of its `extra`
    vante keeps."""

    platform: str
    account_id: str | None = None
    hints: Mapping[str, str] = field(default_factory=dict)
    flags: Mapping[str, str] = field(default_factory=dict)


def read_allowlist(path: Path) -> dict[str, Module]:
    """The modules on the allowlist at `path`, in file order, by user-scanner module name."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise WrapperError(f"{path}: not a readable TOML module allowlist: {error}") from None
    modules: dict[str, Module] = {}
    for name, entry in data.items():
        if not _MODULE.fullmatch(name) or not isinstance(entry, dict):
            raise WrapperError(f"{path}: {name!r} isn't a module table")
        unknown = sorted(set(entry) - {"platform", "account_id", "hints", "flags"})
        if unknown:
            raise WrapperError(f"{path}: [{name}] has unknown keys: {', '.join(unknown)}")
        platform = entry.get("platform")
        if not isinstance(platform, str) or not _PLATFORM.fullmatch(platform):
            raise WrapperError(f"{path}: [{name}] needs a platform name like 'github'")
        account_id = entry.get("account_id")
        if account_id is not None and (not isinstance(account_id, str) or not account_id):
            raise WrapperError(f"{path}: [{name}] account_id must name an extra key")
        hints = _attribute_map(path, name, entry, "hints")
        flags = _attribute_map(path, name, entry, "flags")
        modules[name] = Module(platform, account_id, hints, flags)
    if not modules:
        raise WrapperError(f"{path}: the module allowlist names no module")
    return modules


def _attribute_map(path: Path, name: str, entry: Mapping[str, object], key: str) -> dict[str, str]:
    """An entry's map of `extra` keys to the attribute names they get on `has_account_on`."""
    value = entry.get(key, {})
    if not isinstance(value, dict) or not all(
        isinstance(extra, str) and isinstance(attribute, str) and _ATTRIBUTE.fullmatch(attribute)
        for extra, attribute in value.items()
    ):
        raise WrapperError(f"{path}: [{name}] {key} must map extra keys to attribute names")
    return dict(value)


def site_name(module: str) -> str:
    """The `site_name` user-scanner reports for an email module (core/email_orchestrator.py)."""
    if module == "x":
        return "X (twitter)"
    return module.capitalize().replace("_", ".").capitalize()
