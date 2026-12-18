FROM ghcr.io/astral-sh/uv:0.10-python3.13-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra lambda --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --extra lambda --no-editable

FROM python:3.13-slim-bookworm
RUN useradd --uid 10001 --no-create-home connector
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /tmp
USER 10001
# ECS runs this. The webhook Lambdas use the same image with `python -m awslambdaric`.
ENTRYPOINT ["connector"]
