# Wrappers share code through a named build context that the image tag covers

Each adapter image is built from its own directory, so wrappers repeated code, the proxy and SOCKS client included, and a fix in one could miss another. **Shared wrapper code** now lives once, in `adapters/shared/`, a stdlib-only Python package. `fetch-page` and `archive-page` take it first; the other wrappers can move to it the same way. This refines how ADR-0020 builds and tags images; the rest of ADR-0020 stands.

**The build.** An image that needs the shared code copies it from a named build context, `COPY --from=shared *.py /opt/vante/adapters/shared/`, and the build passes `--build-context shared=adapters/shared`. The adapter's directory stays the main context. No second copy is ever committed, so none can go stale. The base image, the tool and the shared code are all fixed by the commit, so a build is as reproducible as before.

**The import.** A wrapper imports `adapters.shared.<module>` in the image and in host pytest alike. The image installs the wrapper as `/opt/vante/__main__.py` and runs the directory `/opt/vante`: Python then puts that directory on the import path, which `-I` otherwise prevents, and the wrapper needs no path manipulation. A wrapper with more than one job keeps its other modules in a package in its own directory, named after the adapter with `_` for `-`, as `adapters/fetch-page/fetch_page/`. The image copies it to `/opt/vante/fetch_page/`, so the same rule makes it importable as `fetch_page`, and `pyproject.toml` puts the adapter's directory on the import path of pytest and ty. A relative import, or `adapters.<name>.<module>`, wouldn't do: the wrapper runs as `__main__`, and a name with a `-` can't be imported by a statement.

**The tag.** The tag stays `<TOOL_VERSION>-<tree>`. For an image that takes the shared code, `<tree>` is the first 12 hex digits of the SHA-256 over two git tree hashes, the adapter directory's and `adapters/shared/`'s, so a change to either gives a new tag and a rebuild. For any other image it stays the directory's own git tree hash. `.github/scripts/adapter_tree.py` decides which by looking for a use of the `shared` context in the Dockerfile.

**No stale copy.** `images.yml` passes the `shared` context only to images whose tag covers it, so an image can't be built from it without its tag covering it. The smoke test also compares the shared code inside each image it built with the commit's and fails on a difference.

**The default User-Agent** of `fetch-page` is written down only in vante's config. vante always sends the configured value in the adapter's settings, so the wrapper has no default and refuses a run without one.

The cost is that a change to any shared module rebuilds every image that takes the package, also when its wrapper doesn't import that module.

## Considered Options

- A copy committed in each adapter directory, with a script that syncs it and a CI check for drift: builds and tags stay as they are, but every change shows up once per adapter, and the copies depend on the check.
- `adapters/` as the build context of every image: the same result, but each build sees every adapter's files, and all Dockerfile paths change.
- A shared base image published by vante: ADR-0020 rejected one, and a change would need two rounds of publishing and pinning.
- A package installed from PyPI or a wheel: wrappers stop being stdlib-only, and the code gets its own releases.
- The shared code in vante's own package, so the User-Agent could be imported by both: wrappers would depend on the layout of a package that isn't in the image.
