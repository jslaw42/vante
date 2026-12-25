"""Check functions and files against the size and complexity limits.

    size_limits.py               check, as pre-commit does
    size_limits.py --shrink      drop and lower exceptions the code no longer needs
    size_limits.py --regenerate  rewrite the exception list from the current code

The limits are in pyproject.toml: ruff's own settings for functions and
`[tool.size-limits]` for files. Code that was over a limit when the limits came in is listed
in .github/size-exceptions.txt with its recorded size. The check fails on code over a limit
that isn't listed, on listed code that grew past its recorded size, and on entries no longer
needed. `--regenerate` also records new and grown violations, so it isn't a way to pass the check.
"""

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

EXCEPTIONS = Path(".github/size-exceptions.txt")
SHRINK = "uv run python .github/scripts/size_limits.py --shrink"

HEADER = f"""\
# Code over the size and complexity limits, with its recorded size. This list only shrinks:
# split the code instead of adding or raising an entry.
# After shrinking code: {SHRINK}
"""

RULES = {
    "C901": "complexity",
    "PLR0912": "branches",
    "PLR0913": "arguments",
    "PLR0915": "statements",
}
"""The ruff rules that measure a function, and what each one counts."""


class Subject(NamedTuple):
    """One measured property of a file, or of a function in it."""

    path: str
    function: str
    """The qualified name, or empty for the file itself."""
    metric: str

    @property
    def place(self) -> str:
        return f"{self.path}::{self.function}" if self.function else self.path


class Excess(NamedTuple):
    size: int
    limit: int


def _ruff(root: Path, *args: str) -> str:
    command = [sys.executable, "-m", "ruff", "check", *args]
    result = subprocess.run(  # noqa: S603 - this environment's ruff with fixed arguments
        command, cwd=root, check=True, stdout=subprocess.PIPE, text=True
    )
    return result.stdout


def _qualified_names(path: Path) -> dict[int, str]:
    """Return the qualified name of each function and class in `path` by its first line."""
    names: dict[int, str] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names[child.lineno] = prefix + child.name
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(ast.parse(path.read_bytes()), "")
    return names


def _oversized_functions(root: Path) -> dict[Subject, Excess]:
    found: dict[Subject, Excess] = {}
    names: dict[str, dict[int, str]] = {}
    select = f"--select={','.join(RULES)}"
    # The exception list is the only way around a limit, not `noqa` or `per-file-ignores`.
    no_ignores = ("--ignore-noqa", "--config=lint.per-file-ignores={}")
    report = _ruff(root, select, *no_ignores, "--exit-zero", "--output-format=json")
    for diagnostic in json.loads(report):
        path = Path(diagnostic["filename"]).relative_to(root).as_posix()
        if diagnostic["code"] not in RULES:
            sys.exit(f"{path}: {diagnostic['message']}")
        counts = re.search(r"\((\d+) > (\d+)\)", diagnostic["message"])
        if counts is None:
            sys.exit(f"can't read ruff's message: {diagnostic['message']}")
        excess = Excess(int(counts[1]), int(counts[2]))
        if path not in names:
            names[path] = _qualified_names(root / path)
        # Ruff points at the name, which a line continuation can put below the `def`.
        row = max(line for line in names[path] if line <= diagnostic["location"]["row"])
        function = names[path][row]
        subject = Subject(path, function, RULES[diagnostic["code"]])
        # Functions that share a name, such as a property and its setter, share an entry.
        found[subject] = max(excess, found.get(subject, excess))
    return found


def _oversized_files(root: Path) -> dict[Subject, Excess]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    limit = pyproject["tool"]["size-limits"]["max-file-lines"]
    found: dict[Subject, Excess] = {}
    for name in _ruff(root, "--show-files").splitlines():
        path = Path(name)
        if path.suffix not in {".py", ".pyi"}:
            continue
        size = path.read_bytes().count(b"\n")
        if size > limit:
            found[Subject(path.relative_to(root).as_posix(), "", "lines")] = Excess(size, limit)
    return found


def _read_exceptions(path: Path) -> dict[Subject, int]:
    recorded: dict[Subject, int] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line or line.startswith("#"):
            continue
        entry = re.fullmatch(r"(.+?)(?:::(\S+))? ([a-z]+) (\d+)", line)
        if entry is None:
            sys.exit(f"{EXCEPTIONS}:{number}: not an exception: {line}")
        subject = Subject(entry[1], entry[2] or "", entry[3])
        if subject in recorded:
            sys.exit(f"{EXCEPTIONS}:{number}: listed twice: {line}")
        recorded[subject] = int(entry[4])
    return recorded


def _write_exceptions(path: Path, recorded: dict[Subject, int]) -> None:
    """Write one sorted entry per line, with a blank line between files.

    Git conflicts on changes to neighbouring lines. The blank line lets two branches lower
    entries of neighbouring files, or one of them remove entries, without a conflict.
    """
    text = HEADER
    previous = None
    for subject, size in sorted(recorded.items()):
        if subject.path != previous:
            text += "\n"
            previous = subject.path
        text += f"{subject.place} {subject.metric} {size}\n"
    path.write_text(text, encoding="utf-8")


def _problems(current: dict[Subject, Excess], recorded: dict[Subject, int]) -> list[str]:
    found: list[str] = []
    for subject, (size, limit) in sorted(current.items()):
        measured = f"{subject.place}: {size} {subject.metric}"
        if subject not in recorded:
            found.append(f"{measured}, limit {limit}; split it by responsibility")
        elif size > recorded[subject]:
            found.append(f"{measured}, recorded {recorded[subject]}; it may only shrink")
    found += [
        f"{subject.place}: exception for {subject.metric} is no longer needed; run `{SHRINK}`"
        for subject in sorted(recorded.keys() - current.keys())
    ]
    return found


def main(argv: list[str], root: Path) -> int:
    parser = argparse.ArgumentParser(description="Check the size and complexity limits.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--shrink", action="store_true", help="drop and lower exceptions")
    mode.add_argument("--regenerate", action="store_true", help="rewrite the exception list")
    options = parser.parse_args(argv)

    root = root.resolve()
    current = _oversized_functions(root) | _oversized_files(root)
    if options.regenerate:
        recorded = {subject: excess.size for subject, excess in current.items()}
        _write_exceptions(root / EXCEPTIONS, recorded)
        return 0
    recorded = _read_exceptions(root / EXCEPTIONS)
    if options.shrink:
        recorded = {
            subject: min(size, current[subject].size)
            for subject, size in recorded.items()
            if subject in current
        }
        _write_exceptions(root / EXCEPTIONS, recorded)
    problems = _problems(current, recorded)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], Path(__file__).parents[2]))
