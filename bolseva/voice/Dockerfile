# syntax=docker/dockerfile:1.7
# BolSeva voice agent. Build context: the voice/ folder.

# ---- builder: resolve wheels into an isolated venv ---------------------------------------
FROM python:3.11-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy VIRTUAL_ENV=/opt/venv
RUN uv venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv uv pip install -r /tmp/requirements.txt

# Pre-download model files (Silero VAD and any plugin assets) so startup needs no network.
ENV HF_HOME=/opt/models PATH="/opt/venv/bin:$PATH"
COPY agent.py workflow.py config.yaml prompts.yaml /app/
WORKDIR /app
RUN mkdir -p /opt/models && python agent.py download-files

# ---- runtime: slim image, non-root ----------------------------------------------------------
FROM python:3.11-slim AS runtime
ENV PATH="/opt/venv/bin:$PATH" HF_HOME=/opt/models PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --create-home --uid 10001 agent
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/models /opt/models
COPY --chown=agent:agent agent.py workflow.py config.yaml prompts.yaml /app/
WORKDIR /app
USER agent

# The worker serves a health endpoint on 8081 in production mode (`start`).
EXPOSE 8081
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8081/', timeout=2).status == 200 else 1)"

CMD ["python", "agent.py", "start"]
