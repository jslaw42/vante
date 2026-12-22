"""Only `vante.agents`, `vante.llm` and `vante.telemetry` may import LangChain or LangGraph.

This enforces the framework seam from ADR-0005 by parsing every source file under ``src/vante``
(including lazy imports inside functions and ``TYPE_CHECKING`` blocks) and checking that CLI
startup does not load LangChain eagerly.
"""

import subprocess
import sys
from collections.abc import Iterable

import pytest
from source_imports import SRC_ROOT, Import, file_imports, imports_in, source_files

ALLOWED_MODULES = ("vante.agents", "vante.llm", "vante.telemetry")
FORBIDDEN_PREFIXES = ("langchain", "langgraph", "langsmith")


def _is_allowed(module: str) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in ALLOWED_MODULES)


def _is_forbidden_import(target: str) -> bool:
    top_level = target.split(".", 1)[0]
    return top_level.startswith(FORBIDDEN_PREFIXES)


def _forbidden(imports: Iterable[Import]) -> list[tuple[int, str]]:
    return [(found.line, found.module) for found in imports if _is_forbidden_import(found.module)]


def test_only_allowed_modules_import_langchain_or_langgraph() -> None:
    violations: list[str] = []
    for module, path in source_files().items():
        if _is_allowed(module):
            continue
        for lineno, target in _forbidden(file_imports(module, path)):
            rel = path.relative_to(SRC_ROOT.parent)
            violations.append(f"{rel}:{lineno} ({module}) imports {target}")

    assert violations == [], (
        "Modules outside vante.agents, vante.llm and vante.telemetry must not import "
        "LangChain/LangGraph/LangSmith (ADR-0005):\n" + "\n".join(violations)
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import langchain_core\n", [(1, "langchain_core")]),
        ("from langgraph.graph import StateGraph\n", [(1, "langgraph.graph")]),
        ("from langsmith import Client\n", [(1, "langsmith")]),
        (
            "def helper():\n    from langchain_anthropic import ChatAnthropic\n",
            [(2, "langchain_anthropic")],
        ),
        ('importlib.import_module("langchain_core")\n', [(1, "langchain_core")]),
        ('import_module(name="langgraph.graph")\n', [(1, "langgraph.graph")]),
        ('__import__("langsmith")\n', [(1, "langsmith")]),
        ('importlib.import_module("vante.config")\n', []),
        ("from vante.config import Config\n", []),
    ],
)
def test_boundary_checker_detects_top_level_and_lazy_imports(
    source: str, expected: list[tuple[int, str]]
) -> None:
    assert _forbidden(imports_in(source, "<test>", "vante")) == expected


@pytest.mark.parametrize(
    ("module", "allowed"),
    [
        ("vante.agents", True),
        ("vante.agents.lead", True),
        ("vante.llm", True),
        ("vante.llm.anthropic", True),
        ("vante.telemetry", True),
        ("vante.cli", False),
        ("vante.config", False),
        ("vante.store.store", False),
        ("vante.agents_tools", False),
    ],
)
def test_allowed_module_matching(module: str, allowed: bool) -> None:
    assert _is_allowed(module) is allowed


def test_importing_vante_cli_does_not_load_langchain_or_langgraph() -> None:
    script = (
        "import sys\n"
        "import vante.cli\n"
        "loaded = sorted(m for m in sys.modules "
        "if m.split('.', 1)[0].startswith(('langchain', 'langgraph', 'langsmith')))\n"
        "assert not loaded, f'unexpectedly loaded: {loaded}'\n"
    )
    subprocess.run(  # noqa: S603 - our own interpreter on our own script
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
