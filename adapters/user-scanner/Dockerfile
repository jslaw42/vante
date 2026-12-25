# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The user-scanner adapter: kaifcodec's user-scanner (MIT, see LICENSE in the image), the
# allowlist of its email modules this adapter runs, and a stdlib-only wrapper that speaks
# vante's adapter contract (adapters/AGENTS.md, ADR-0020).

# A new version must pass the allowlist's checks before it merges (allowlist.toml), so
# renovate.json never automerges this one.
# renovate: datasource=pypi depName=user-scanner
ARG TOOL_VERSION=1.5.2.7

# user-scanner and its dependencies, pinned in requirements.txt, are installed from wheels into a
# virtual environment on the same base as the final stage, so the environment copies over as is.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS tool
ARG TOOL_VERSION
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/user-scanner \
 && /opt/user-scanner/bin/pip install --only-binary=:all: \
      -r /tmp/requirements.txt "user-scanner==${TOOL_VERSION}" \
 # The read-only image can't cache bytecode at run time, so compile it now.
 && /opt/user-scanner/bin/python -m compileall -q /opt/user-scanner \
 && mkdir /out \
 && find /opt/user-scanner -path "*/user_scanner-${TOOL_VERSION}.dist-info/*" -name LICENSE \
      -exec cp {} /out/LICENSE \; \
 && test -f /out/LICENSE

# The Python base every adapter wrapper shares.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ARG TOOL_VERSION
# Runs as any UID with a read-only root: HOME is the writable /tmp.
ENV ADAPTER_VERSION=$TOOL_VERSION HOME=/tmp
COPY --from=tool /opt/user-scanner /opt/user-scanner
COPY --from=tool /out/LICENSE /usr/share/doc/user-scanner/LICENSE
COPY allowlist.toml /opt/vante/allowlist.toml
# Python runs the directory as a program, which puts it on the import path even with -I, so the
# wrapper finds its own modules in user_scanner, and the shared wrapper code as adapters.shared, the
# names as in the repository (ADR-0040).
COPY wrapper.py /opt/vante/__main__.py
COPY user_scanner/*.py /opt/vante/user_scanner/
COPY --from=shared *.py /opt/vante/adapters/shared/
USER 65534:65534
ENTRYPOINT ["python3", "-I", "-B", "/opt/vante"]
