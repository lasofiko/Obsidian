FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend backend
COPY frontend frontend
COPY collectors collectors
COPY ml ml
COPY configs configs
COPY alembic.ini .
COPY migrations migrations
