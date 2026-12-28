# Headless Linux/NAS runtime image for QQBot Core (OneBot v11 / Official Bot / OpenAI-compatible / Agent modes)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    QQBOT_HOME=/app

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md config.yaml.example ./
COPY src/ ./src/

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -e ".[voice]"

RUN mkdir -p /app/data/logs

VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, pathlib, sys; sys.path.insert(0, '/app/src'); import version; assert version.APP_VERSION and pathlib.Path(os.environ.get('QQBOT_HOME', '/app'), 'src', 'main.py').is_file()" || exit 1

CMD ["python", "-X", "utf8", "-u", "src/main.py", "--home", "/app", "--config", "/app/config.yaml"]
