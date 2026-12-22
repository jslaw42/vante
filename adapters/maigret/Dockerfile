# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The maigret adapter: maigret (MIT, see LICENSE in the image) with the site database its
# release ships, and a stdlib-only wrapper that speaks vante's adapter contract
# (adapters/AGENTS.md, ADR-0020).

# renovate: datasource=pypi depName=maigret
ARG TOOL_VERSION=0.6.7

# maigret is installed from PyPI into a virtual environment on the shared Python base, so the
# final stage only copies it. Wheels need no compiler; the few sdists build with the stdlib.
# The published image is pinned by digest in images.lock, so its dependencies never change
# under an analyst once it ships.
FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS tool
ARG TOOL_VERSION
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PIP_NO_INPUT=1
RUN python -m venv /opt/maigret \
 && /opt/maigret/bin/pip install "maigret==${TOOL_VERSION}" \
 && /opt/maigret/bin/maigret --version \
 && mkdir /out \
 && cp "$(find /opt/maigret/lib -path "*/maigret-${TOOL_VERSION}.dist-info/*" -name LICENSE* | head -n 1)" /out/LICENSE \
 # The site database ships inside the package; the image never updates it (--no-autoupdate).
 && test -f "$(/opt/maigret/bin/python -c 'import maigret, pathlib; print(pathlib.Path(maigret.__file__).parent / "resources" / "data.json")')"

# The Python base every adapter wrapper shares.
FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f
ARG TOOL_VERSION
# Runs as any UID with a read-only root: HOME is the writable /tmp.
ENV ADAPTER_VERSION=$TOOL_VERSION HOME=/tmp
COPY --from=tool /opt/maigret /opt/maigret
COPY --from=tool /out/LICENSE /usr/share/doc/maigret/LICENSE
# Python runs the directory as a program, which puts it on the import path even with -I, so the
# wrapper finds the shared wrapper code as adapters.shared, the name as in the repository (ADR-0040).
COPY wrapper.py /opt/vante/__main__.py
COPY --from=shared *.py /opt/vante/adapters/shared/
USER 65534:65534
ENTRYPOINT ["python3", "-I", "-B", "/opt/vante"]
