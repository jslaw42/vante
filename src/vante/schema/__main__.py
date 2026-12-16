"""Write the adapter contract's JSON Schema: `python -m vante.schema [PATH]`.

Without a path it overwrites `contract.schema.json` next to the schema models.
"""

import sys
from pathlib import Path

from vante.schema.contract import contract_json_schema

DEFAULT_PATH = Path(__file__).with_name("contract.schema.json")


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else DEFAULT_PATH
    path.write_text(contract_json_schema(), encoding="utf-8")


if __name__ == "__main__":
    main()
