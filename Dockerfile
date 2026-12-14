# syntax=docker/dockerfile:1
FROM node:24-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.2 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY src/ src/
RUN uv sync --locked --no-dev
# public data only: build_data.py copies nothing but the NADAC table and openFDA labels
COPY data/pharmaguard.db data/pharmaguard.db
COPY --from=web /web/dist web/dist
RUN useradd --uid 10001 --no-create-home app
USER app
ENV PATH=/app/.venv/bin:$PATH PHARMAGUARD_DB=/app/data/pharmaguard.db PHARMAGUARD_WEB=/app/web/dist
EXPOSE 8000
CMD ["uvicorn", "pharmaguard.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
