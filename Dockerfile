# Standalone module image. Build from THIS repository root:
#   docker build -t vade-mcp-bridge .
#
# The official SDK is installed from the package index (the deployment image
# registry mirrors `vade-sdk==0.1.*`). No packaging step: the module is run as
# `python -m mcp_bridge`, so the source tree on PYTHONPATH is enough.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    MODULE_KEY_PATH=/data/module.key \
    VADE_DATA_DIR=/data \
    BRIDGE_CONFIG=/data/bridge.toml

WORKDIR /app

# vade-sdk carries the Noise/WS client; websockets + cryptography are its
# runtime wheels. No MCP SDK is installed: the bridge speaks JSON-RPC itself.
RUN pip install --no-cache-dir "vade-sdk==0.1.*" "websockets>=13" "cryptography>=42"

COPY src /app/src
COPY config.example.toml /app/config.example.toml
COPY manifest.json /app/manifest.json

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin vade \
    && mkdir -p /data && chown -R 10001:10001 /data

USER 10001:10001
VOLUME ["/data"]

# Mount /data/bridge.toml (mode 0600) and pass upstream credentials as env vars
# named by `headers_env` / `env_from`. Never bake them into the image.
#
# Split instances (D39) means one container per upstream:
#   docker run ... -e BRIDGE_UPSTREAM=kb vade-mcp-bridge
# The aggregate mode is explicit: -e BRIDGE_UPSTREAM=all.
STOPSIGNAL SIGTERM
CMD ["python", "-m", "mcp_bridge", "--core", "wss://core:8443"]
