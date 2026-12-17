# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The subfinder adapter: ProjectDiscovery's subfinder (MIT, see LICENSE.md in the image) and
# a stdlib-only wrapper that speaks vante's adapter contract (adapters/AGENTS.md, ADR-0020).

# renovate: datasource=go depName=github.com/projectdiscovery/subfinder/v2
ARG TOOL_VERSION=v2.17.0

# subfinder is built from the tagged module, cross-compiled on the build platform. The Go
# checksum database verifies the module's source, so the build is pinned by TOOL_VERSION.
FROM --platform=$BUILDPLATFORM golang:1.26-alpine@sha256:d34389256c71ba781b9caf896befc399bc5327885fe91de8d3edf449a6c04b2c AS tool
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
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d
ARG TOOL_VERSION
# Runs as any UID with a read-only root: HOME is the writable /tmp.
ENV ADAPTER_VERSION=$TOOL_VERSION HOME=/tmp
COPY --from=tool /out/subfinder /usr/local/bin/subfinder
COPY --from=tool /out/LICENSE.md /usr/share/doc/subfinder/LICENSE.md
COPY wrapper.py /opt/vante/wrapper.py
USER 65534:65534
ENTRYPOINT ["python3", "-I", "-B", "/opt/vante/wrapper.py"]
