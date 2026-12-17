"""Only `vante.agents`, `vante.llm` and `vante.telemetry` may import LangChain or LangGraph.

This enforces the framework seam from ADR-0005 by parsing every source file under ``src/vante``
(including lazy imports inside functions and ``TYPE_CHECKING`` blocks) and checking that CLI
startup does not load LangChain eagerly.
"""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).parents[1] / "src"
ALLOWED_MODULES = ("vante.agents", "vante.llm", "vante.telemetry")
FORBIDDEN_PREFIXES = ("langchain", "langgraph", "langsmith")


def _module_name(path: Path, root: Path = SRC_ROOT) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
    return ".".join(parts)


def _is_allowed(module: str) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in ALLOWED_MODULES)


def _is_forbidden_import(target: str) -> bool:
    top_level = target.split(".", 1)[0]
    return top_level.startswith(FORBIDDEN_PREFIXES)


_DYNAMIC_IMPORTERS = frozenset({"__import__", "import_module"})


def _dynamic_import_target(node: ast.Call) -> str | None:
    func = node.func
    name = (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else None
    )
    if name not in _DYNAMIC_IMPORTERS:
        return None
    arg: ast.expr | None = node.args[0] if node.args else None
    if arg is None:
        for keyword in node.keywords:
            if keyword.arg == "name":
                arg = keyword.value
                break
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return None


def _forbidden_imports_in_source(source: str, filename: str) -> list[tuple[int, str]]:
    tree = ast.parse(source, filename=filename)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_import(alias.name):
                    found.append((node.lineno, alias.name))
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and _is_forbidden_import(node.module)
        ):
            found.append((node.lineno, node.module))
        elif isinstance(node, ast.Call):
            target = _dynamic_import_target(node)
            if target is not None and _is_forbidden_import(target):
                found.append((node.lineno, target))
    return found


def test_only_allowed_modules_import_langchain_or_langgraph() -> None:
    violations: list[str] = []
    for path in sorted((SRC_ROOT / "vante").rglob("*.py")):
        module = _module_name(path)
        if _is_allowed(module):
            continue
        for lineno, target in _forbidden_imports_in_source(path.read_text(), str(path)):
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
    assert _forbidden_imports_in_source(source, "<test>") == expected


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
