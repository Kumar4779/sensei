# syntax=docker/dockerfile:1
#
# Sensei core: the gateway as a reproducible container (#46). See CONTAINER.md.
#
#   docker build -t sensei-core packages/core
#
# The build context is packages/core only (no local state: .dockerignore). Dependencies come from pyproject.toml,
# pinned by container/constraints.txt. No key, token or secret is an ARG or ENV here: they arrive at run time.

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# An unprivileged user that owns only its data volume.
RUN groupadd --system --gid 10001 sensei \
 && useradd --system --uid 10001 --gid sensei --create-home --home-dir /home/sensei --shell /usr/sbin/nologin sensei \
 && install -d -o sensei -g sensei -m 0700 /data

WORKDIR /build
COPY container/constraints.txt ./container/constraints.txt
COPY pyproject.toml ./
COPY sensei_core ./sensei_core
# A regular (non-editable) install: the package, its manifests and its UI land root-owned in site-packages,
# where the running user can read them but not rewrite them (Slice 24's guardrail manifests included).
RUN pip install --constraint container/constraints.txt . \
 && cd / && rm -rf /build

# The runtime contract: everything else comes from the environment at `docker run` (CONTAINER.md).
#   SENSEI_HOME           the data volume: memory, runs, traces, the egress log, the cost ledger
#   SENSEI_GATEWAY_PORT   the port inside the container
#   SENSEI_GATEWAY_ALLOW_LAN=1  bind 0.0.0.0 inside the container; publish it on the host as 127.0.0.1:<port>
#   SENSEI_KEY_SOURCE=env API keys from the environment (KIMI_API_KEY), injected at run time; no Keychain here
#   SENSEI_BACKENDS       real (Ollama + Kimi) or fake (smoke checks)
ENV SENSEI_HOME=/data \
    SENSEI_GATEWAY_PORT=8765 \
    SENSEI_GATEWAY_ALLOW_LAN=1 \
    SENSEI_KEY_SOURCE=env \
    SENSEI_BACKENDS=real

VOLUME ["/data"]
USER sensei
WORKDIR /home/sensei
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('SENSEI_GATEWAY_PORT', '8765'), timeout=4)"]

ENTRYPOINT ["python", "-m", "sensei_core.gateway"]
