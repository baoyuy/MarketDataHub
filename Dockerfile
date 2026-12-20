FROM --platform=$BUILDPLATFORM node:24-alpine AS charts
WORKDIR /src
COPY package*.json ./
RUN npm ci --ignore-scripts --omit=dev --no-audit --no-fund

FROM --platform=$BUILDPLATFORM golang:1.26.11-alpine AS stream-builder

WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
ARG TARGETARCH
RUN CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH go build -trimpath -ldflags="-s -w" -o /out/stream ./cmd/stream


FROM python:3.13.11-slim-bookworm AS runtime

ARG APP_UID=10001
ARG APP_GID=10001
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MDH_DATA_DIR=/app/data \
    MDH_STATIC_DIR=/app/web \
    MDH_WEB_HOST=0.0.0.0 \
    MDH_WEB_PORT=8080 \
    MDH_ARCHIVE_INTERVAL=5 \
    MDH_ARCHIVE_BATCH=10000

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "$APP_GID" marketdatahub \
    && useradd --uid "$APP_UID" --gid "$APP_GID" --no-create-home --shell /usr/sbin/nologin marketdatahub

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --requirement requirements.txt
COPY archive.py archive_metrics.py bridge.py collector.py compaction.py container_health.py health.py releases.py storage.py verifier.py web.py ./
COPY skills/nofx-futures-analysis/scripts ./skills/nofx-futures-analysis/scripts
COPY web ./web
COPY --from=charts /src/node_modules/lightweight-charts/LICENSE ./node_modules/lightweight-charts/
COPY --from=charts /src/node_modules/lightweight-charts/dist/lightweight-charts.standalone.production.js ./node_modules/lightweight-charts/dist/
COPY --from=stream-builder /out/stream ./bin/stream
RUN mkdir -p /app/data \
    && chown -R marketdatahub:marketdatahub /app/data \
    && chmod 0755 /app/bin/stream

ARG MDH_REVISION=""
ARG MDH_VERSION=""
ENV MDH_REVISION=${MDH_REVISION} MDH_VERSION=${MDH_VERSION}

USER marketdatahub
EXPOSE 8080
STOPSIGNAL SIGTERM
CMD ["python3", "-B", "web.py"]
