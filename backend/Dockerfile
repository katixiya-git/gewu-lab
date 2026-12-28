FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app/backend

COPY backend/requirements.txt ./requirements.txt
# MySQL 8 默认 caching_sha2_password，PyMySQL 连接需要 cryptography
RUN pip install --no-cache-dir -r requirements.txt "cryptography>=44,<52"

COPY backend/ ./
COPY docs/knowledge /app/docs/knowledge

RUN mkdir -p /app/backend/uploads

EXPOSE 8000

CMD ["sh", "-c", "python -m scripts.init_db && python -m scripts.seed_users && python -m scripts.seed_labs && python -m scripts.seed_devices && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
