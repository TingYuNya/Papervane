FROM python:3.12-slim AS dependencies

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

FROM dependencies AS application
COPY LICENSE ./
COPY alembic.ini ./
COPY alembic ./alembic
COPY apps/*.py ./apps/
COPY apps/api/__init__.py ./apps/api/
COPY apps/api/app ./apps/api/app
COPY apps/bot ./apps/bot
COPY apps/collector ./apps/collector
COPY apps/notifications ./apps/notifications
COPY apps/worker ./apps/worker
COPY infra/__init__.py ./infra/
COPY infra/deploy/__init__.py infra/deploy/backup_sqlite.py infra/deploy/validate_ip_env.py ./infra/deploy/
COPY scripts/__init__.py scripts/bootstrap_owner.py scripts/migrate_sqlite_to_database.py ./scripts/

# Only the worker and the two in-process test delivery entry points need Chromium.
# https://playwright.dev/python/docs/browsers#chromium-headless-shell
FROM dependencies AS capture
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN pip install --no-cache-dir playwright==1.66.0 \
    && python -m playwright install --with-deps --only-shell chromium \
    && apt-get install -y --no-install-recommends fonts-noto-cjk fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 delivery \
    && useradd --uid 10001 --gid delivery --create-home --shell /usr/sbin/nologin delivery \
    && install -d -m 0700 -o delivery -g delivery /var/cache/relaydesk-media/content
COPY --from=application /app /app
USER 10001:10001

FROM capture AS archive
COPY apps/archive ./apps/archive
CMD ["python", "-m", "apps.archive"]

# Keep the original lightweight default for migrations, collection and notifications.
FROM application AS runtime
