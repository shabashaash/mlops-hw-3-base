# base images are pinned in docker-compose.yml
FROM ghcr.io/astral-sh/uv:0.11.24 AS uv

FROM python:3.12-slim AS base

COPY --from=uv /uv /uvx /bin/

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY nimbus ./nimbus
COPY conf ./conf
COPY prompts ./prompts
COPY data ./data
COPY tools ./tools
COPY tests ./tests

RUN uv sync --locked --no-dev

FROM base AS tests
# contract tests need only the test runner, the model stays a fake
RUN uv sync --locked
CMD ["python", "-m", "pytest", "tests", "-q"]

FROM base AS runtime
CMD ["python", "-m", "nimbus.api.agent"]
