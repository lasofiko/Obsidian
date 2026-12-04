FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend backend
COPY frontend frontend
COPY .streamlit .streamlit
COPY collectors collectors
COPY ml ml
COPY configs configs
COPY alembic.ini .
COPY migrations migrations
COPY shared shared
COPY data/evaluation/development.json data/evaluation/development.json
COPY tests tests
