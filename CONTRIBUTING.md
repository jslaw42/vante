# Contributing

vante is built first for its author's own investigations. Issues are welcome. For pull requests, **open an issue first** and wait until the change is agreed; unsolicited PRs may be closed.

## Setup

```sh
uv sync
uv run pre-commit install
```

`pre-commit install` sets up both the pre-commit hooks (lockfile check, ruff, size limits, ty, actionlint, zizmor) and the `commit-msg` hook (commitlint). The commitlint hook needs Node.js 22.12 or newer on your `PATH`.

## Checks

CI runs the same two commands, with coverage added to pytest; run them before you push:

```sh
uv run pre-commit run --all-files
uv run pytest
```

Tests must not touch the network; pytest-socket blocks it.

### Coverage

CI measures branch coverage of `src/vante` and `adapters`, and fails when the total drops below `fail_under` in `pyproject.toml`. Run the same measurement locally:

```sh
uv run pytest --cov
```

It needs the full suite and is slower than plain `uv run pytest`, which doesn't measure coverage. When you run only some tests, add `--cov-fail-under=0`. The report goes to the terminal; nothing is uploaded.

If a change drops the total below the floor, add the missing tests instead of lowering the floor.

### Size limits

One of the pre-commit hooks limits the size and complexity of functions and files; [AGENTS.md](AGENTS.md#size-limits) has the numbers and what to do about them. Code that was already over a limit is listed in `.github/size-exceptions.txt`. When reviewing, treat a new or raised entry as a finding unless it follows code that moved.

If a merge conflicts in the list, take either side and run `uv run python .github/scripts/size_limits.py --shrink`, which drops and lowers entries to match the merged code.

A maintainer can rewrite the whole list from the current code. This also records new and grown violations, so don't use it to get past the check:

```sh
uv run python .github/scripts/size_limits.py --regenerate
```

## Workflow

- Branch off `main`. `main` only changes through pull requests, which are squash-merged.
- Commit messages and PR titles follow [Conventional Commits](https://www.conventionalcommits.org/). Allowed types: `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`. Scopes are optional. Mark breaking changes with `!` or a `BREAKING CHANGE:` footer.
- The PR title becomes the commit on `main`, and release-please builds the changelog and the next version from it. A title that isn't a Conventional Commit is left out of the changelog.
- Keep one concern per PR.

## Releases

Releases are automated with [release-please](https://github.com/googleapis/release-please). It keeps a release PR open that collects the changelog and version bump; merging that PR tags the release and publishes to PyPI. Never edit `CHANGELOG.md` or the version by hand.

vante uses SemVer and stays on `0.x` until the v1 scope in [docs/design.md](docs/design.md) is complete. While on `0.x`, breaking changes bump the minor version and features bump the patch version.

## Decisions and vocabulary

- Use the terms defined in [GLOSSARY.md](GLOSSARY.md). Add new domain terms there.
- Hard-to-reverse decisions get an ADR in [docs/adr/](docs/adr/).
