FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    ANECHOIC_DB_PATH=/app/data/anechoic_index.sqlite \
    ANECHOIC_CONFIG_DIR=/app/configs

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "anechoic_lab_index.http_server", "--host", "0.0.0.0", "--port", "8000"]
