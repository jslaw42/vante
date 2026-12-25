"""Fail when a file has more lines than `max-file-lines` in pyproject.toml's `[tool.size-limits]`.

    file_length.py FILE...

pre-commit passes every Python file. ruff has no rule for a file's length; it checks the limits
for functions.
"""

import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[2]


def main(files: list[str]) -> int:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    limit = pyproject["tool"]["size-limits"]["max-file-lines"]
    status = 0
    for file in files:
        length = (ROOT / file).read_bytes().count(b"\n")
        if length > limit:
            print(f"{file}: {length} lines, limit {limit}; split it by responsibility")
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
