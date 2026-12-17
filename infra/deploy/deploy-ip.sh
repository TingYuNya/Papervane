#!/bin/sh
set -eu

ENV_FILE=${1:-.env.ip}
COMPOSE_FILE=${COMPOSE_FILE:-docker-compose.ip.yml}

python3 infra/deploy/validate_ip_env.py "$ENV_FILE"
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" config >/dev/null
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" build

docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d postgres redis
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" run --rm api alembic upgrade head

if [ -f import/relaydesk.db ]; then
  docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" run --rm \
    -v "$PWD/import:/import:ro" \
    -e SOURCE_DATABASE_URL=sqlite:////import/relaydesk.db \
    api sh -ec 'TARGET_DATABASE_URL="$DATABASE_URL" python -m scripts.migrate_sqlite_to_database'
  mv import/relaydesk.db "import/relaydesk.db.imported.$(date +%Y%m%d%H%M%S)"
fi

if [ "${START_RUNTIME:-false}" != "true" ]; then
  echo "基础环境和数据迁移已完成；停止旧 Bot/Collector/Worker 后，再设置 START_RUNTIME=true 执行本脚本完成切换"
  docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" ps
  exit 0
fi

docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d

docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" ps
