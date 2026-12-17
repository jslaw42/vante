# Adapter images

Each container adapter lives in `adapters/<name>/`, where `<name>` matches `[a-z0-9][a-z0-9-]*`:

- `manifest.toml`: the adapter manifest, the single source of truth for what the adapter accepts and produces, its scope, batching, timeout, proxy support, required keys and default `[resources]`. The format and its strict checks are documented in `src/vante/adapters/manifest.py`. It has no `version`; vante takes that from the image tag in `src/vante/images.lock` (ADR-0020). Each manifest ships in vante's wheel. A directory without one, such as `egress-forwarder/`, is an image but not an adapter.
- `Dockerfile`: the wrapped tool plus its wrapper, hardened as described in [docs/design.md](../docs/design.md) §5 "Containers". The image runs as a non-root user and works with a read-only root filesystem and all capabilities dropped. Pin base images by digest.
- The wrapped tool's version is declared once in the `Dockerfile`, directly under a Renovate comment so the version gets updated automatically:

  ```dockerfile
  # renovate: datasource=pypi depName=holehe
  ARG TOOL_VERSION=1.61
  ```

- The wrapper reads input entities as JSON on stdin, writes JSONL in vante's entity/relation/evidence schema to stdout, and writes raw tool output to the mounted artifact directory (ADR-0002).

Image tags are computed, never written by hand: `<TOOL_VERSION>-<tree>`. `TOOL_VERSION` may use letters, digits, `.`, `_` and `-`, and `<tree>` is the first 12 characters of the git tree hash of `adapters/<name>/`. Any change to the directory gives a new tag, so a published tag never changes content.

Before adding an adapter, confirm the wrapped tool's license allows redistributing it in an image.

`.github/workflows/images.yml` builds every adapter whose tag isn't published yet. On PRs it only builds. On `main` it pushes to GHCR, signs the image with cosign and opens a PR that regenerates `src/vante/images.lock` from `adapters/`. Each run reconciles all adapters, so a cancelled run is caught up by the next one; run the workflow manually to force that.
