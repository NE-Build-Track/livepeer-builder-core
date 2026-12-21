# Builds the engine from this checkout (context: repository root; see /.dockerignore).
# CI builds this image and runs `lpb smoke` and a /readyz check in it (job `container`).
FROM python:3.12.16-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY . .
RUN pip install --no-cache-dir ".[server,postgres,mcp]"
RUN useradd --system --uid 10001 --home-dir /data lpb && mkdir -p /data && chown lpb:lpb /data
USER lpb
WORKDIR /data
# Two of the engine's defaults differ here on purpose: the database is on the /data volume (the default
# is ./livepeer-builder.db), and the public listener takes every interface of the container, which
# Compose publishes on the host's loopback (the default host is 127.0.0.1). The port is the default.
ENV LPB_DATABASE_URL=sqlite+aiosqlite:////data/livepeer-builder.db LPB_HTTP_HOST=0.0.0.0 LPB_HTTP_PORT=8080
EXPOSE 8080
CMD ["lpb", "serve"]
