#!/bin/sh
# PostToolUse hook: format the Python file Claude just wrote or edited.
file=$(jq -r '.tool_input.file_path // empty')
case "$file" in
  *.py | *.pyi)
    cd "$CLAUDE_PROJECT_DIR" && uv run --quiet ruff format --quiet "$file" >/dev/null 2>&1
    ;;
esac
exit 0
