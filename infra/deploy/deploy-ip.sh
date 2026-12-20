#!/bin/sh
set -eu
umask 077

ENV_FILE=${1:-.env.ip}
COMPOSE_FILE=${COMPOSE_FILE:-docker-compose.ip.yml}
MODE=
ACTION=${2:-}
usage() {
    echo "用法：./infra/deploy/deploy-ip.sh .env.ip [--https|--web] [--check|--start|--confirm-owner]" >&2
    exit 1
}
[ "$#" -le 3 ] || usage
case "$ACTION" in
    --https|--web) MODE=$ACTION; ACTION=${3:-} ;;
    *) [ "$#" -le 2 ] || usage ;;
esac
case "$ACTION" in
    ""|--check|--start|--confirm-owner) ;;
    *) usage ;;
esac

compose() {
    # Pin profiles on every command so startup cannot inherit a web profile
    # that was absent when the maintenance configuration was checked.
    set -- --profile notifications "$@"
    if [ "$MODE" = "--https" ]; then
        docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -f docker-compose.https.yml --profile web "$@"
    elif [ "$MODE" = "--web" ]; then
        docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" --profile web "$@"
    else
        docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
    fi
}

# Do not log rendered variables, error excerpts from .env, or database parameters.
NOTIFICATIONS=$(
    compose --profile maintenance config --format json 2>/dev/null |
        python3 infra/deploy/validate_ip_env.py "$ENV_FILE" --rendered --notification-mode ${MODE:+"$MODE"}
)
case "$NOTIFICATIONS" in
    enabled|disabled) echo "服务器部署配置检查通过" ;;
    *) echo "无法确认通知服务配置，请重新执行检查" >&2; exit 1 ;;
esac
case "$ACTION" in
    --check) exit 0 ;;
    --confirm-owner)
        compose run --rm bootstrap python -m scripts.bootstrap_owner --confirm
        exit 0 ;;
esac
compose --profile maintenance build
compose up -d postgres redis
if ! compose run --rm bootstrap alembic upgrade head >/dev/null 2>&1; then
    echo "数据库升级失败，未启动应用。请检查数据库连接、旧演示账号的平台权限和升级说明。" >&2
    exit 1
fi

if [ "${IMPORT_SQLITE:-false}" = "true" ]; then
    if [ ! -f import/relaydesk.db ] || [ -L import ] || [ -L import/relaydesk.db ]; then
        echo "请先把 SQLite 一致性备份放到 import/relaydesk.db，不要使用符号链接" >&2
        exit 1
    fi
    compose run --rm \
        -v "$PWD/import/relaydesk.db:/import/relaydesk.db:ro" \
        -e SOURCE_DATABASE_URL=sqlite:////import/relaydesk.db \
        bootstrap sh -ec 'TARGET_DATABASE_URL="$DATABASE_URL" python -m scripts.migrate_sqlite_to_database'
    echo "导入完成，原备份已保留。再次部署前请取消 IMPORT_SQLITE"
elif [ -f import/relaydesk.db ]; then
    echo "检测到备份，未自动导入。如需导入空库，请显式设置 IMPORT_SQLITE=true"
fi

if [ "$ACTION" != "--start" ]; then
    echo "数据库准备完成。停止旧服务并核对数据后，再加 --start 启动服务"
    compose ps
    exit 0
fi

if [ -z "$MODE" ]; then
    echo "仅启动 Bot 和后台服务。若从旧版迁移，务必停掉旧的 web、api、caddy 并核实端口已关闭。"
fi
# Start only the requested services. Never prune other profiles or volumes.
set -- bot collector worker
case "$MODE" in
    --web) set -- "$@" api web ;;
    --https) set -- "$@" api web caddy ;;
esac
if [ "$NOTIFICATIONS" = enabled ]; then
    set -- "$@" notifications
else
    compose stop notifications
fi
compose up -d "$@"
compose ps
