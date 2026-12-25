# vante

An OSINT agent harness: a Python CLI in `src/vante/` and adapter container images in `adapters/`. [docs/design.md](docs/design.md) is the spec; read the sections a task touches before changing behaviour.

## Done means green

```sh
uv run pre-commit run --all-files   # lockfile, ruff (fixes in place), size limits, ty, workflow linters
uv run pytest
```

Both pass before you push. CI runs the same two commands, with `--cov` added to pytest, which fails below a [coverage floor](CONTRIBUTING.md#coverage). Run `uv run pytest --cov` when you add code or remove, move or rewrite tests.

Tests never touch the network: pytest-socket blocks it. Fake the LLM, adapters and container runs instead of calling them.

## Size limits

pre-commit fails on a function over 10 cyclomatic complexity, 12 branches, 50 statements or 5 arguments (not counting `self`), and on a Python file over 500 lines, tests included. The numbers live in `pyproject.toml`.

- Split by responsibility: give each part one job and a name that says it. Don't cut a function or file at an arbitrary line to get under a number.
- Look for an existing helper, in `src/` or in the tests' `fake_*.py` and `conftest.py`, before writing a new one.
- Don't add exceptions or raise the limits. `.github/size-exceptions.txt` lists the code that was already over them with its recorded size, and only shrinks. When you move listed code to another file or rename it, change its entry to match, with the same or a smaller size.
- After shrinking listed code, run `uv run python .github/scripts/size_limits.py --shrink` and commit the list.

## Workflow

- Work on a branch off `main` and land it through a PR. `main` is squash-merged only.
- Commit messages and PR titles are Conventional Commits; allowed types are in `.commitlintrc.yaml`. The PR title becomes the commit on `main` and drives the changelog and the version bump, so choose the type by its effect on users: `feat` for a new capability, `fix` for a bug users would see, and `refactor`/`test`/`docs`/`build`/`ci`/`chore` for everything internal. Breaking changes get `!`.
- One concern per PR.
- Automation owns `CHANGELOG.md`, the version in `pyproject.toml`, `.release-please-manifest.json` and `src/vante/images.lock`. Leave them to it.

## Vocabulary and decisions

- Domain terms come from [GLOSSARY.md](GLOSSARY.md). Use them exactly, and add a term there when you introduce one.
- Hard-to-reverse decisions are recorded in [docs/adr/](docs/adr/). Read the relevant ADR before changing anything it covers. A new decision of that kind gets the next-numbered ADR in the same format.

## Invariants

- **Provenance:** every entity and relation points to evidence. Anything an LLM infers or extracts is a claim until the analyst confirms it (ADR-0003).
- **Secrets** come only from the global config, `VANTE_*` environment variables or the OS keychain. Project and investigation configs refuse them (ADR-0014).
- **External tools** run only in vante's hardened containers (ADR-0009).
- **Telemetry:** vante sends none, and LangSmith tracing stays off unless vante's own config enables it (ADR-0010).
- **Package layout:** every module belongs to an area and imports only from lower layers. Read [ADR-0041](docs/adr/0041-package-areas-and-import-layers.md) before adding, splitting or moving a module. Never add an exception to `tests/import_exceptions.txt`; a line only changes when a split moves its import.

## Area guides

- [adapters/AGENTS.md](adapters/AGENTS.md): read before working on an adapter image or the adapter contract.
- [evals/README.md](evals/README.md): the north-star eval, which runs outside the wheel and pytest against a test persona whose ground truth stays outside the repository.
