# syntax=docker/dockerfile:1.7
FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir .

FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_ENV=production \
    ARTIFACT_ROOT=/data/artifacts \
    GENERATED_PROJECT_ROOT=/data/generated-projects

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 sdlc \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin sdlc \
    && mkdir -p /app /data/artifacts /data/generated-projects \
    && chown -R sdlc:sdlc /app /data

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=sdlc:sdlc alembic.ini ./
COPY --chown=sdlc:sdlc src ./src
COPY --chown=sdlc:sdlc config ./config

USER sdlc

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "multi_agent_sdlc.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
