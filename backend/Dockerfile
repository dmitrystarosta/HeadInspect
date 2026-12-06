FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN addgroup --system headinspect && adduser --system --ingroup headinspect headinspect

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Data directory for the optional statistics SQLite (volume mounted at /data,
# see compose.yaml); owned by the non-root user the API runs as.
RUN mkdir -p /data && chown headinspect:headinspect /data
USER headinspect

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
