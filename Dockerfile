FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    FLOWFORGE_HOST=0.0.0.0 \
    FLOWFORGE_PORT=8000 \
    FLOWFORGE_DB_PATH=/data/flowforge.sqlite3

WORKDIR /app

RUN groupadd --system flowforge \
    && useradd --system --gid flowforge --home-dir /app --no-create-home \
        --shell /usr/sbin/nologin flowforge \
    && mkdir -p /data \
    && chown -R flowforge:flowforge /data /app

COPY --chown=flowforge:flowforge pyproject.toml README.md LICENSE ./
COPY --chown=flowforge:flowforge src ./src

USER flowforge

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).close()"]

CMD ["python", "-m", "flowforge.cli", "serve"]
