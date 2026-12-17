FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml .
RUN pip install --upgrade pip && pip install .

COPY bot ./bot

RUN useradd -m -u 1000 aiteam && chown -R aiteam:aiteam /app
USER aiteam

CMD ["python", "-m", "bot.main"]
