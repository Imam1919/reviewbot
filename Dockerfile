FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first so code changes don't re-download them
COPY pyproject.toml README.md ./
COPY reviewbot ./reviewbot
RUN pip install ".[server]"

COPY alembic.ini ./
COPY migrations ./migrations

# Don't run as root
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
CMD ["uvicorn", "reviewbot.server.api:app", "--host", "0.0.0.0", "--port", "8000"]
