FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Bratislava

COPY src/ ./src/
COPY web/ ./web/
COPY config/ ./config/
COPY data/ ./data/
COPY chrome-extension/ ./chrome-extension/

EXPOSE 8765

CMD ["python", "src/server.py"]
