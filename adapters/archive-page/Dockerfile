# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The archive-page adapter: trafilatura (Apache-2.0, see /usr/share/doc/trafilatura/LICENSE; its
# dependencies' licenses stay in their dist-info directories under /opt/venv) and a stdlib-only
# wrapper that speaks vante's adapter contract (adapters/AGENTS.md, ADR-0020).

# renovate: datasource=pypi depName=trafilatura
ARG TOOL_VERSION=2.4.0

# trafilatura is installed from wheels only, every one checked against requirements.txt's hashes,
# into a virtual environment on the same base as the final stage, so its paths stay valid there.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS tool
ARG TOOL_VERSION
COPY requirements.txt /tmp/requirements.txt
RUN grep -qx "trafilatura==${TOOL_VERSION} \\\\" /tmp/requirements.txt \
 || { echo "requirements.txt doesn't pin trafilatura==${TOOL_VERSION}" >&2; exit 1; }
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check \
      --require-hashes --only-binary=:all: --no-deps -r /tmp/requirements.txt \
 && mkdir -p /out \
 && cp "/opt/venv/lib/python3.15/site-packages/trafilatura-${TOOL_VERSION}.dist-info/licenses/LICENSE" /out/LICENSE

# The Python base every adapter wrapper shares.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ARG TOOL_VERSION
# Runs as any UID with a read-only root: HOME is the writable /tmp.
ENV ADAPTER_VERSION=$TOOL_VERSION HOME=/tmp
COPY --from=tool /opt/venv /opt/venv
COPY --from=tool /out/LICENSE /usr/share/doc/trafilatura/LICENSE
# Python runs the directory as a program, which puts it on the import path even with -I, so the
# wrapper finds its own modules in archive_page, and the shared wrapper code as adapters.shared, the
# names as in the repository (ADR-0040).
COPY wrapper.py /opt/vante/__main__.py
COPY archive_page/*.py /opt/vante/archive_page/
COPY --from=shared *.py /opt/vante/adapters/shared/
USER 65534:65534
ENTRYPOINT ["python3", "-I", "-B", "/opt/vante"]
