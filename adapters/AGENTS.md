# Adapter images

Each container adapter lives in `adapters/<name>/`, where `<name>` matches `[a-z0-9][a-z0-9-]*`:

- `Dockerfile`: the wrapped tool plus its wrapper, hardened as described in [docs/design.md](../docs/design.md) §5 "Containers". The image runs as a non-root user and works with a read-only root filesystem and all capabilities dropped.
- `VERSION`: the image tag, `<tool-version>-r<rev>`. Bump `<rev>` for wrapper-only changes and reset it to `r1` when the tool version changes. Every change to the directory needs a new `VERSION`, because merging to `main` pushes that tag and would overwrite an existing one.
- The wrapper reads input entities as JSON on stdin, writes JSONL in vante's entity/relation/evidence schema to stdout, and writes raw tool output to the mounted artifact directory (ADR-0002).

Before adding an adapter, confirm the wrapped tool's license allows redistributing it in an image.

`.github/workflows/images.yml` builds every changed adapter on PRs. On `main` it pushes the image to GHCR, signs it and opens a PR that pins the new digest in `src/vante/images.lock`.
