# The app image: webhook intake, Temporal worker and CLI, one image, chosen by
# the command Container Apps starts it with (see infra/azure/apps.tf).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY README.md ./
RUN uv sync --locked --no-dev

FROM python:3.12-slim
RUN useradd --uid 10001 --create-home app
WORKDIR /app
COPY --from=build --chown=app:app /app /app
ENV PATH=/app/.venv/bin:$PATH PYDANTIC_AI_NO_BANNER=1 PYTHONUNBUFFERED=1
USER app
EXPOSE 8080
CMD ["ci-triage", "serve", "--engine", "temporal", "--host", "0.0.0.0", "--port", "8080"]
