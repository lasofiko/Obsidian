FROM python:3.12.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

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
USER factscope
