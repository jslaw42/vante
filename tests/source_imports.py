"""Reads which modules a source file imports, for the tests that enforce import rules."""

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from importlib.util import resolve_name
from pathlib import Path

SRC_ROOT = Path(__file__).parents[1] / "src"
_DYNAMIC_IMPORTERS = frozenset({"__import__", "import_module"})


@dataclass(frozen=True)
class Import:
    """One import: `from <module> import <names>`, or without names `import <module>`."""

    line: int
    module: str
    names: tuple[str, ...] = ()


def source_files() -> dict[str, Path]:
    """Every module of vante by its dotted name."""
    return {_module_name(path): path for path in sorted((SRC_ROOT / "vante").rglob("*.py"))}


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC_ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


@cache
def file_imports(module: str, path: Path) -> tuple[Import, ...]:
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    return tuple(imports_in(path.read_text(encoding="utf-8"), str(path), package))


def imports_in(source: str, filename: str, package: str) -> Iterator[Import]:
    """Every import in `source`, including those inside functions, `TYPE_CHECKING` blocks and
    `import_module` calls. Relative ones are resolved against `package`."""
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield Import(node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            yield Import(node.lineno, module, tuple(alias.name for alias in node.names))
        elif isinstance(node, ast.Call):
            target = _dynamic_import_target(node)
            if target is not None:
                anchor = _string_argument(node, 1, "package") or package
                yield Import(node.lineno, resolve_name(target, anchor))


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
    return _string_argument(node, 0, "name")


def _string_argument(node: ast.Call, position: int, keyword: str) -> str | None:
    """The literal string passed at `position` or as `keyword`, if there is one."""
    named = [found.value for found in node.keywords if found.arg == keyword]
    arg = next(iter([*node.args[position : position + 1], *named]), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return None
