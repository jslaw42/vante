# Adapters

## Native adapters

A native adapter lives in `src/vante/adapters/<name>.py`; `dns.py` is the reference. It sends every HTTP request through one `vante.adapters.http.SourceClient` per run, built on the run context's client, so it backs off on 429 and 5xx, honours `Retry-After` and gives up after a bounded number of retries (M5, "Rate limits"). Catch `SourceError` per subject and yield `error.outcome(subject.id)`: a persistent 429 reports the subject `rate_limited`, any other give-up `failed`, and the run goes on with the other subjects. After a rate limit the client sends nothing more in that run, so the remaining subjects come back `rate_limited` at once. A source that answers a client over its limits with a block instead of a 429, as XposedOrNot does with a 403, is `rate_limited` too: the adapter raises `RateLimitedError` and stops asking.

Pass a `RetryPolicy` only when the source needs one, such as crt.sh retrying 404 and timeouts, and a shared `RequestPace` when the source publishes a rate limit, as GLEIF does. A limit too long to wait out in a run, such as Gravatar's 100 an hour, gets no pace: the run reports `rate_limited` instead. For a source with both kinds, pace only the short one, as `xposedornot` does. A request timeout shorter than the manifest's goes in `send(..., timeout=...)`, and the manifest's timeout must cover what the run's requests and their waits can add up to; the `vante.adapters.http` docstring gives the bound. Tests never sleep: the autouse `backoff_waits` fixture records the waits instead. Replay recorded responses through `httpx2.MockTransport`, rate limits and partial failures included.

## Snapshot attributes

An attribute that describes the time of the lookup, such as an IP's open ports, goes in the manifest's `snapshot_attributes` (ADR-0039). Every entity record a run returns is then a complete answer for those names: leaving one out says it has no value now and removes the earlier one. So return no entity record for a subject whose lookup failed. A name belongs to one adapter on each entity type it produces; ingest refuses it from any other adapter, and in a claim.

## Adapter images

Each container adapter lives in `adapters/<name>/`, where `<name>` matches `[a-z0-9][a-z0-9-]*`. How vante runs the image (flags, mounts, stdin and stdout) is ADR-0020; `subfinder/` is the reference for wrapping a command-line tool, `archive-page/` for a wrapper that sends its own requests.

- `manifest.toml`: the adapter manifest, the single source of truth for what the adapter accepts and produces, its scope, batching, timeout, proxy support, required keys, default `[resources]`, the config settings it receives and, where the source restricts commercial use or requires credit, its `terms` of use. The format and its strict checks are documented in `src/vante/adapters/manifest.py`. It has no `version`; vante takes that from the image tag in `src/vante/images.lock` (ADR-0020). Each manifest ships in vante's wheel. A directory without one, such as `egress-forwarder/`, is an image but not an adapter.
  `settings = ["top_sites"]` gives the wrapper that key of the adapter's own config section, `[maigret]` for `maigret` and `[fetch_page]` for `fetch-page`, as `settings.top_sites` in its `AdapterInput`. To add a setting, define it in the adapter's section in `src/vante/config/_adapters.py`, list it in `tests/test_config_layers.py` and declare it in the manifest. A new section also needs one field in `Config` in `src/vante/config/_sections.py`, marked with the layers that may set it; the container runner needs no change. Only plain strings, numbers and booleans can be declared, because settings travel on stdin and a URL can carry credentials. A secret must be typed as `SecretStr` or a URL in the config, or this check can't see it. `timeout_seconds` is the runner's own and every adapter gets it. The rules are in `src/vante/adapters/settings.py`. Like any manifest change, a new declaration gives the image a new tag, and vante sends the setting to the still pinned image too, so a wrapper has to ignore settings it doesn't know.
- `Dockerfile`: a multi-stage build that copies the wrapped tool onto the shared Python base, `python:<version>-slim` pinned by digest, in the same version and digest as every other adapter, so Renovate moves them together. Pin every base image by digest. The image must work as any UID with a read-only root, all capabilities dropped and only `/tmp` writable: set `ENV HOME=/tmp`, and make the default `USER` non-root (vante passes the analyst's UID).
- The wrapped tool's version is declared once, as a global `ARG` before the first `FROM`, directly under a Renovate comment so the version gets updated automatically. `images.yml` reads exactly one `ARG TOOL_VERSION=` line, so stages that need it redeclare it without a value (`ARG TOOL_VERSION`). The final stage exposes it as `ENV ADAPTER_VERSION=$TOOL_VERSION` for the wrapper's header.

  ```dockerfile
  # renovate: datasource=go depName=github.com/projectdiscovery/subfinder/v2
  ARG TOOL_VERSION=v2.17.0
  ```

- `wrapper.py`: the wrapper, stdlib-only Python. When it has more than one job, such as running the tool and checking what the tool found, its other modules go in a package beside it, named after the adapter with `_` for `-`: `fetch-page/fetch_page/`. They import as `fetch_page.<module>` in the image, pytest and ty alike. `wrapper.py` keeps `run()` and `main()`. A new package needs a `COPY` line in the Dockerfile (below) and its adapter's directory in `pyproject.toml`, in pytest's `pythonpath` and ty's `root`. It reads an `AdapterInput` on stdin, writes contract records as JSONL on stdout (header first) and writes the raw tool output to `/artifacts`, declared with an artifact record (ADR-0002, ADR-0016). It maps `ADAPTER_PROXY`, when set, to the tool's own proxy option, keeping it out of argv because the URL may carry credentials. When `ADAPTER_REPLAY` names a file of recorded tool output, it uses that instead of running the tool. Importing it has no side effects: host pytest imports it as `adapters.<name>.wrapper` (with `importlib.import_module` when the name has a `-`), and ruff and ty check it like vante's code.
- `adapters/shared/`: the shared wrapper code (ADR-0040), one stdlib-only package that wrappers import as `adapters.shared.<module>`. It is neither an image nor an adapter. Use it instead of repeating code, and put code there once a second wrapper needs it:
  - `contract.py`: the container a wrapper runs in, reading the `AdapterInput`, the timeout setting, recorded tool output, artifact and outcome records, writing the output, and the entrypoint's exit status. Nothing in it is about one tool.
  - `budget.py`: what is left of the run's time budget, and the clock it runs by.
  - `proxy.py`: checking `ADAPTER_PROXY` for a tool that takes the URL itself, given the schemes it supports, and HTTP and SOCKS5 proxies for a wrapper that sends its own requests.
  - `responses.py` and `extraction.py`: HTTP responses, their replay and text extraction, for the wrappers that read pages.

  An image takes it with these lines in its Dockerfile's final stage. The wrapper is installed as `__main__.py` and Python runs the directory, which makes the import work under `-I`:

  ```dockerfile
  COPY wrapper.py /opt/vante/__main__.py
  COPY fetch_page/*.py /opt/vante/fetch_page/
  COPY --from=shared *.py /opt/vante/adapters/shared/
  ENTRYPOINT ["python3", "-I", "-B", "/opt/vante"]
  ```

  The second line is only for a wrapper with a package of its own. `tests/test_adapter_image_layout.py` runs every wrapper from exactly the files these lines copy.

  `shared` is a named build context, so a local build names it: `docker build --build-context shared=adapters/shared adapters/<name>`. Never copy the files into an adapter's directory.

Every adapter has tests in `tests/test_adapter_<name>.py`, with further `tests/test_adapter_<name>_<behaviour>.py` files for a large wrapper: golden tests that replay recorded tool output from `tests/fixtures/<name>/` through the wrapper and check the records against vante's contract models and ingest. `tests/fixtures/<name>/smoke.json` drives the image's smoke test in `images.yml`; its format is described above the `smoke` job there.

Image tags are computed, never written by hand: `<TOOL_VERSION>-<tree>`. `TOOL_VERSION` may use letters, digits, `.`, `_` and `-`, and `<tree>` is 12 hex digits from `.github/scripts/adapter_tree.py`: the start of the git tree hash of `adapters/<name>/` or, for an image that takes the shared wrapper code, of a hash over that and the tree hash of `adapters/shared/`. Any change to what an image is built from gives a new tag, so a published tag never changes content. A change to the shared code therefore rebuilds every image that takes it.

Before adding an adapter, confirm the wrapped tool's license allows redistributing it in an image, and ship the license file in the image.

A tool whose modules can contact the people it looks up, such as user-scanner, gets a module allowlist: `allowlist.toml` in the adapter directory names the modules the wrapper runs, each with why it can't notify the account holder. The wrapper runs no other module. Renovate never automerges such a tool's version bump (`renovate.json`), because every module has to be checked again before it merges.

`.github/workflows/images.yml` builds every adapter whose tag isn't published yet, and first smoke-tests it: it runs the image hardened and without a network over its replay fixture and checks the output against the contract's JSON Schema. On PRs it only builds. On `main` it pushes to GHCR, signs the image with cosign and opens a PR that regenerates `src/vante/images.lock` from `adapters/`. Each run reconciles all adapters, so a cancelled run is caught up by the next one; run the workflow manually to force that.
