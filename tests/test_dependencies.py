"""Every third-party package imported in `src/vante` is one of the project's own dependencies.

A package that arrives only through another one disappears when that one drops it.
"""

import re
import sys
import tomllib
from collections.abc import Iterable, Mapping
from functools import cache
from importlib.machinery import all_suffixes
from importlib.metadata import distributions
from pathlib import Path

import pytest
from source_imports import SRC_ROOT, Import, file_imports, imports_in, source_files

PYPROJECT = SRC_ROOT.parent / "pyproject.toml"


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared() -> frozenset[str]:
    """The names in `[project] dependencies`, read from the file so an edit counts at once."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    names = (re.match(r"[\w.-]+", requirement) for requirement in project["dependencies"])
    return frozenset(_normalized(name.group()) for name in names if name is not None)


@cache
def _owners() -> Mapping[str, frozenset[str]]:
    """The installed distributions that ship each module. Going by module instead of top-level
    package tells apart the ones that share a namespace, such as `langgraph`."""
    owners: dict[str, set[str]] = {}
    suffixes = tuple(all_suffixes())
    for distribution in distributions():
        owner = _normalized(distribution.name)
        for file in distribution.files or ():
            if not file.name.endswith(suffixes):
                continue
            parts = [*file.parts[:-1], file.name.split(".", 1)[0]]
            if parts[-1] == "__init__":
                parts.pop()
            owners.setdefault(".".join(parts), set()).add(owner)
    return {module: frozenset(names) for module, names in owners.items()}


def _undeclared(imports: Iterable[Import], declared: frozenset[str]) -> list[str]:
    """What to declare for each import that no declared dependency ships."""
    found: list[str] = []
    for imported in imports:
        if imported.module.split(".", 1)[0] in {"vante", *sys.stdlib_module_names}:
            continue
        modules = [imported.module]
        if imported.module not in _owners() and imported.names:
            # A namespace package has no file of its own; the names are its modules.
            modules = [f"{imported.module}.{name}" for name in imported.names]
        for module in modules:
            owners = _owners().get(module, frozenset())
            if not owners & declared:
                shipped_by = " or ".join(sorted(owners)) or "no installed package"
                found.append(f"{imported.line} imports {module}, shipped by {shipped_by}")
    return found


def test_every_third_party_import_is_a_declared_dependency() -> None:
    declared = _declared()
    violations = [
        f"{_relative(path)}:{violation}"
        for module, path in source_files().items()
        for violation in _undeclared(file_imports(module, path), declared)
    ]

    assert violations == [], (
        "Declare each of these packages under `[project] dependencies` in pyproject.toml:\n"
        + "\n".join(violations)
    )


def _relative(path: Path) -> str:
    return path.relative_to(SRC_ROOT.parent).as_posix()


@pytest.mark.parametrize(
    ("source", "declared", "expected"),
    [
        ("import json\nfrom vante.config import Config\nfrom . import keys\n", set(), []),
        ("import httpcore\n", {"httpcore"}, []),
        ("import httpcore\n", {"httpx"}, ["1 imports httpcore, shipped by httpcore"]),
        ("import dns.resolver\n", {"dnspython"}, []),
        ("import dns.resolver\n", set(), ["1 imports dns.resolver, shipped by dnspython"]),
        (
            "def lazy():\n    from pydantic_core import ErrorDetails\n",
            {"pydantic"},
            ["2 imports pydantic_core, shipped by pydantic-core"],
        ),
        ("from langgraph.graph import StateGraph\n", {"langgraph"}, []),
        (
            "from langgraph.checkpoint.base import BaseCheckpointSaver\n",
            {"langgraph"},
            ["1 imports langgraph.checkpoint.base, shipped by langgraph-checkpoint"],
        ),
        (
            "from langgraph import graph, prebuilt\n",
            {"langgraph"},
            ["1 imports langgraph.prebuilt, shipped by langgraph-prebuilt"],
        ),
        (
            "import not_installed\n",
            {"httpx"},
            ["1 imports not_installed, shipped by no installed package"],
        ),
    ],
)
def test_the_check_names_the_package_to_declare(
    source: str, declared: set[str], expected: list[str]
) -> None:
    assert _undeclared(imports_in(source, "<test>", "vante"), frozenset(declared)) == expected
