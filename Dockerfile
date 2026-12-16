# Stage 1: build the dashboard. Only its built files go into the final image, so it has no Node.
FROM node:22-slim AS dashboard
WORKDIR /dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci
COPY dashboard/ ./
RUN npm run build

# Stage 2: the Python app.
FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY app ./app
COPY --from=dashboard /dashboard/dist ./dashboard/dist
ENV PATH="/app/.venv/bin:$PATH"

# One process: with RUN_POLLER=true the poller runs as a thread inside it, so never add --workers.
# Render sets PORT. Elsewhere it defaults to 8080.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
