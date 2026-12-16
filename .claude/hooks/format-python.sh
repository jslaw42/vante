#!/bin/sh
# PostToolUse hook: format the Python file Claude just wrote or edited.
cd "$CLAUDE_PROJECT_DIR" || exit 0
file=$(uv run --quiet python -c 'import json, sys; print(json.load(sys.stdin).get("tool_input", {}).get("file_path", ""))') || {
  echo "format-python: could not read the hook input" >&2
  exit 0
}
case "$file" in
  *.py | *.pyi) uv run --quiet ruff format --quiet "$file" >/dev/null 2>&1 ;;
esac
exit 0
