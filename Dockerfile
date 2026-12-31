FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/forwarder.db \
    BOT_SESSION_PATH=/app/data/bot_session

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY advanced_forwarder.py ./
COPY forwarder ./forwarder
COPY scripts ./scripts

RUN mkdir -p /app/data

VOLUME ["/app/data"]

CMD ["python", "advanced_forwarder.py"]
