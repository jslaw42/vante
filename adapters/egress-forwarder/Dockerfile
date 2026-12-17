# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The egress forwarder: a stdlib-only TCP relay from a proxied run's internal network to its
# proxy (ADR-0021). vante starts it hardened like an adapter, but it isn't one: no manifest.

# The forwarder is vante's own code, so no Renovate datasource tracks it. TOOL_VERSION is the
# version of what vante relies on (listen port, UPSTREAM_* variables, --probe), in semver:
# bump the major for a change vante must follow, the minor or patch for anything else. The
# image tag adds the tree hash, so any change to this directory gives a new tag anyway.
ARG TOOL_VERSION=1.0.0

# The Python base every adapter wrapper shares.
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d
ARG TOOL_VERSION
# Runs as any UID with a read-only root: HOME is the writable /tmp.
ENV FORWARDER_VERSION=$TOOL_VERSION HOME=/tmp
COPY forwarder.py /opt/vante/forwarder.py
USER 65534:65534
EXPOSE 1080
ENTRYPOINT ["python3", "-I", "-B", "/opt/vante/forwarder.py"]
