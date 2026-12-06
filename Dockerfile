FROM ghcr.io/astral-sh/uv:0.8.22 AS uv
FROM python:3.12.12-slim-bookworm AS tooling
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app

FROM tooling AS app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENV PATH="/app/.venv/bin:${PATH}" UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --group dev

RUN groupadd --gid 10001 factscope && useradd --uid 10001 --gid 10001 --create-home factscope \
    && install -d -o factscope -g factscope /app/tender-cache
COPY backend backend
COPY frontend frontend
COPY .streamlit/config.toml .streamlit/config.toml
COPY collectors collectors
COPY ml ml
COPY configs configs
COPY alembic.ini .
COPY migrations migrations
COPY shared shared
COPY data/evaluation/development.json data/evaluation/development.json
COPY tests tests
# COPY preserves local file modes. Make packaged code and fixtures readable
# by the unprivileged runtime user, without changing their ownership.
RUN chmod -R a+rX backend frontend collectors ml configs migrations shared tests .streamlit data \
    pyproject.toml uv.lock alembic.ini
USER factscope
