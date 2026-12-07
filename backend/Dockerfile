FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

# LightGBM / scikit-learn need libgomp at runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY scripts ./scripts
# 迁移随镜像进容器：scripts/dev 的初始化脚本会直接 apply_migrations，
# 镜像里没有 migrations/ 会在「迁移」这一步抛 no migrations found。
COPY migrations ./migrations

RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

# S-10 的 Celery app；任务名见 backend.tasks
CMD ["celery", "-A", "backend.worker", "worker", "--loglevel=info", "--concurrency=1"]
