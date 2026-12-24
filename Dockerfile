FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install ".[dev,bench]"

COPY alembic.ini ./
COPY migrations ./migrations
COPY tests ./tests
COPY bench ./bench

EXPOSE 8000
CMD ["uvicorn", "agromon.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
