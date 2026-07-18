# Builds the SSR minimal runtime as a runnable image: `python -m ssr.sdk.host`,
# the background host process an AgentRuntime.start(spec) normally spawns
# locally (see ssr/sdk/host.py) — this image lets it run out-of-process
# instead, e.g. alongside Miloco in Docker.
#
# Mirror overrides for restricted/CN networks — none of these change *what*
# gets installed, only *where from*:
#
#   --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.11-slim   swap the base-image registry
#   --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple    swap the pip index
#   --build-arg APT_MIRROR=mirrors.aliyun.com                             swap the apt mirror
#
# Prefer `python scripts/docker_build.py` over calling `docker build`
# directly — it drives this same build with a live step-by-step progress
# view and has --pip-mirror/--apt-mirror/--registry-mirror shortcuts for the
# common CN mirrors instead of raw --build-arg. See scripts/docker_build.py.

ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

ARG PIP_INDEX_URL=https://pypi.org/simple
# Empty = leave apt's default sources (deb.debian.org) alone.
ARG APT_MIRROR=

# Repoint apt at APT_MIRROR when given. Debian's slim images ship either the
# classic /etc/apt/sources.list or the newer deb822
# /etc/apt/sources.list.d/debian.sources depending on release — patch
# whichever exists rather than assuming one.
RUN if [ -n "$APT_MIRROR" ]; then \
      for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
        [ -f "$f" ] && sed -i \
          -e "s|deb.debian.org|${APT_MIRROR}|g" \
          -e "s|security.debian.org|${APT_MIRROR}|g" \
          "$f"; \
      done; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
# Copy dependency metadata first so `pip install` is cached independently of
# source edits (the common case while iterating), then the package itself.
COPY pyproject.toml README.md ./
COPY ssr ./ssr
RUN pip install --no-cache-dir .

# ~/.ssr (models.json, mcp.json, sessions, indexes, memory.md) — bind-mount a
# host directory onto this for state that should survive a container restart.
ENV SSR_HOME=/data/.ssr
VOLUME ["/data/.ssr"]

# The event bus (ssr/bus/server.py) binds here when self-hosted (BusSpec.url
# unset). srdb's debug server is loopback-only by design and binds an
# ephemeral port, so it is deliberately not exposed here.
EXPOSE 8765

ENTRYPOINT ["python", "-m", "ssr.sdk.host"]
