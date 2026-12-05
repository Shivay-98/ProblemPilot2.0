FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_ENV=production \
    DEBUG=false \
    COOKIE_SECURE=true \
    TRUST_PROXY_HEADERS=true \
    SERVE_LEGACY_FRONTEND=false \
    ALLOW_INSECURE_LOCAL_FALLBACK=false \
    EXECUTION_MODE=docker \
    HOST=0.0.0.0 \
    PORT=8000

# git is required for GitHub publishing; nodejs/npm support generated JS validation/tests
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 appuser \
    && useradd -m -u 1000 -g 1000 -s /bin/bash appuser

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=1000:1000 alembic.ini ./
COPY --chown=1000:1000 alembic ./alembic
COPY --chown=1000:1000 backend ./backend
COPY --chown=1000:1000 frontend ./frontend
COPY --chown=1000:1000 run.py ./

RUN mkdir -p /app/data/sandboxes /app/data/deployments \
    && chown -R 1000:1000 /app

USER 1000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
    CMD sh -c 'curl -fsS "http://127.0.0.1:${PORT:-8000}/api/health/ready" || exit 1'

CMD ["python", "-m", "backend.start"]
