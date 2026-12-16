# Contributing

vante is built first for its author's own investigations. Issues are welcome. For pull requests, **open an issue first** and wait until the change is agreed; unsolicited PRs may be closed.

## Setup

```sh
uv sync
uv run pre-commit install
```

`pre-commit install` sets up both the pre-commit hooks (lockfile check, ruff, ty, actionlint, zizmor) and the `commit-msg` hook (commitlint). The commitlint hook needs Node.js 22.12 or newer on your `PATH`.

## Checks

CI runs the same two commands; run them before you push:

```sh
uv run pre-commit run --all-files
uv run pytest
```

Tests must not touch the network; pytest-socket blocks it.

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
