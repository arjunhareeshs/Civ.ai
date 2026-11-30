# syntax=docker/dockerfile:1.7
# BolSeva backend (FastAPI + LangGraph agent + Playwright). Build context: the backend/ folder.
#   docker compose build backend
# State (SQLite DB, vault key, session artifact folders, caches) lives in the /data volume.

FROM python:3.11-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright PATH="/opt/venv/bin:$PATH"
WORKDIR /app

# 1. Python dependencies from the lockfile (cached layer; app code changes do not rebuild it).
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

# 2. Chromium and its system libraries for Playwright (headless inside the container).
#    Playwright's bundled Node needs libatomic1, which the slim image does not have.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# 3. Application code, non-root user, data volume.
RUN useradd --create-home --uid 10001 bolseva && mkdir -p /data && chown bolseva:bolseva /data
COPY --chown=bolseva:bolseva app ./app
USER bolseva
ENV DATA_DIR=/data BROWSER_HEADLESS=true
VOLUME ["/data"]

# 0.0.0.0 is the container's own interface; docker-compose publishes it on 127.0.0.1 of the host only.
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=4s --start-period=30s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]
