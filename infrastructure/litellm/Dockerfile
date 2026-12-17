FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN pip install --upgrade pip && pip install "litellm[proxy]>=1.60.0"

EXPOSE 4000

CMD ["litellm", "--config", "/app/config.yaml", "--port", "4000", "--num_workers", "1"]
