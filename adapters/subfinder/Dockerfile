# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The subfinder adapter: ProjectDiscovery's subfinder (MIT, see LICENSE.md in the image) and
# a stdlib-only wrapper that speaks vante's adapter contract (adapters/AGENTS.md, ADR-0020).

# renovate: datasource=go depName=github.com/projectdiscovery/subfinder/v2
ARG TOOL_VERSION=v2.17.0

# subfinder is built from the tagged module, cross-compiled on the build platform. The Go
# checksum database verifies the module's source, so the build is pinned by TOOL_VERSION.
FROM --platform=$BUILDPLATFORM golang:1.27-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS tool
ARG TOOL_VERSION TARGETOS TARGETARCH
ENV GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org,direct \
    GOSUMDB=sum.golang.org \
    GOFLAGS="" \
    GONOSUMDB="" \
    GOPRIVATE="" \
    GOINSECURE=""
RUN CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
      go install -trimpath -ldflags="-s -w" \
      "github.com/projectdiscovery/subfinder/v2/cmd/subfinder@${TOOL_VERSION}" \
 && mkdir /out \
 # A cross-compiled binary lands in bin/<os>_<arch>/, a native one in bin/.
 && find "$(go env GOPATH)/bin" -name subfinder -type f -exec cp {} /out/subfinder \; \
 && cp "$(go env GOMODCACHE)/github.com/projectdiscovery/subfinder/v2@${TOOL_VERSION}/LICENSE.md" /out/

# The Python base every adapter wrapper shares.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ARG TOOL_VERSION
# Runs as any UID with a read-only root: HOME is the writable /tmp.
ENV ADAPTER_VERSION=$TOOL_VERSION HOME=/tmp
COPY --from=tool /out/subfinder /usr/local/bin/subfinder
COPY --from=tool /out/LICENSE.md /usr/share/doc/subfinder/LICENSE.md
# Python runs the directory as a program, which puts it on the import path even with -I, so the
# wrapper finds its own modules in subfinder, and the shared wrapper code as adapters.shared, the
# names as in the repository (ADR-0040).
COPY wrapper.py /opt/vante/__main__.py
COPY subfinder/*.py /opt/vante/subfinder/
COPY --from=shared *.py /opt/vante/adapters/shared/
USER 65534:65534
ENTRYPOINT ["python3", "-I", "-B", "/opt/vante"]
