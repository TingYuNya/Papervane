# 服务器部署说明

本目录提供 Papervane 的 Docker Compose 回环部署配置、HTTPS 叠加编排、配置校验脚本及数据库备份脚本。

## 安全默认

- `docker-compose.ip.yml` 默认仅将 Web 入口绑定到宿主机回环地址 `127.0.0.1:8080`，不向公网暴露端口。
- PostgreSQL、Redis 与 FastAPI 仅在 Compose 内部网络互通，不发布宿主机端口。
- `infra/deploy/validate_ip_env.py` 会拒绝缺失强密码或在公网监听模式下开启 Demo 登录的配置。
- 生产环境严禁提交 `.env`、`.env.ip`、数据库备份文件或任何外部凭证至 Git 仓库。

## 1. 准备环境配置

复制模板并填写至少 24 位随机数据库密码、Redis 密码及 Telegram / X 凭证：

```bash
cp .env.ip.example .env.ip
chmod 600 .env.ip
```

## 2. 构建镜像与执行数据库迁移

默认执行仅准备镜像、启动 PostgreSQL / Redis 并完成 Alembic 迁移，不自动启动外部 Bot / Collector / Worker 进程，便于在切换前确认数据状态：

```bash
./infra/deploy/deploy-ip.sh .env.ip
```

确认数据库状态后，显式启用完整运行时服务：

```bash
START_RUNTIME=true ./infra/deploy/deploy-ip.sh .env.ip
```

### 通过 SSH 隧道访问管理面板（无域名模式）

```bash
ssh -L 8080:127.0.0.1:8080 user@your-server-ip
```

随后在本机浏览器访问 `http://127.0.0.1:8080`。

### 启用自动 HTTPS（域名模式）

编辑 `infra/deploy/Caddyfile` 或通过环境变量设置 `SITE_DOMAIN`，再叠加 HTTPS 编排启动：

```bash
SITE_DOMAIN=relay.example.com docker compose \
  --env-file .env.ip \
  -f docker-compose.ip.yml \
  -f docker-compose.https.yml \
  up -d
```

## 3. 数据库备份与 SQLite 导入

执行 PostgreSQL 原子备份（自动生成 SHA-256 校验清单并按保留天数清理旧归档）：

```bash
python3 infra/deploy/backup_postgres.py \
  --env-file .env.ip \
  --compose-file docker-compose.ip.yml \
  --backup-dir backups/postgres \
  --retention-days 7
```

如需从单机 SQLite 一致性备份迁移至空 PostgreSQL：

```bash
python3 infra/deploy/backup_sqlite.py relaydesk.db /tmp/papervane-cutover.db
# 将备份放置于 import/relaydesk.db 后运行 deploy-ip.sh，或手动执行 scripts.migrate_sqlite_to_database
```

`infra/deploy/systemd/` 目录提供按天备份的 systemd service 与 timer 模板，启用前请根据实际部署路径调整工作目录与参数。
