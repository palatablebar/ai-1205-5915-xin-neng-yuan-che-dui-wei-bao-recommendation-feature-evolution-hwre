FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PORT=8000 \
    EV_DB_PATH=/app/var/ev_maint_feats.db

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs/ ./configs/
COPY sample_data/ ./sample_data/
COPY src/ ./src/
COPY docs ./docs
COPY tests ./tests

RUN mkdir -p /app/var

EXPOSE 8000

CMD ["python3", "-m", "ev_maint_feats.server"]
