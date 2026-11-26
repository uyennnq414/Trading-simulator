FROM python:3.12-slim AS app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

FROM app AS test
RUN pip install --no-cache-dir ".[dev]"
COPY tests ./tests
CMD ["pytest"]

FROM app AS runtime
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn trading_simulator.app.main:app --host 0.0.0.0 --port 8000"]
