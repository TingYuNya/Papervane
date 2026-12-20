# Papervane

<p align="center">
  <img src="./assets/papervane-icon.svg" width="96" height="96" alt="Papervane">
</p>

<p align="center">
  <strong>X → Telegram 自动化内容中转服务</strong><br>
  从 X 采集内容，按规则可靠地投递到多个 Telegram 频道。
</p>

<p align="center">
  <a href="./README_EN.md">English</a> ·
  <a href="./DESIGN.md">设计规范</a> ·
  <a href="https://github.com/TingYuNya/Papervane/issues">问题反馈</a>
</p>

## ✨ 项目简介

Papervane 是一个面向个人、团队和自托管环境的 X（Twitter）到 Telegram 自动化转发服务。它将内容采集、规则筛选、媒体处理、队列投递和权限管理放在同一个工作台中。

## 🧩 核心能力

| | 能力 | 说明 |
| --- | --- | --- |
| 📡 | 多源采集 | 支持 `fxtwitter`、RSS / RSSHub、X Filtered Stream，以及断线补偿 |
| 🎯 | 规则筛选 | 按工作空间和频道筛选原创、引用、转帖、回复、图片或视频 |
| 🖼️ | 媒体处理 | 支持图片、视频、动图和多图相册，含 SSRF 校验与磁盘缓存 |
| 🚚 | 可靠投递 | Redis Streams、Consumer Group、超时回收与任务状态追踪 |
| 👥 | 多工作空间 | `owner`、`admin`、`operator`、`viewer` 角色与服务端权限校验 |
| 🤖 | Telegram 集成 | 频道绑定、管理员验证、发信权限检查和定时巡检 |
| 🛡️ | 安全默认 | HttpOnly 会话、Origin 校验、审计日志、白名单媒体下载 |

## 🏗️ 工作方式

```text
X / RSS
   │
   ▼
collector ──► PostgreSQL ──► Redis Streams ──► worker ──► Telegram
                  ▲              ▲
              web / API          bot
```

- `collector` 负责采集、去重和创建投递任务
- `api` 提供认证、工作空间和资源管理
- `worker` 处理媒体并调用 Telegram Bot API
- `bot` 负责频道绑定和权限巡检
- `web` 提供 React 管理面板

## 🚀 快速开始

### 环境要求

- Python `3.12+`
- Node.js `>= 22.12`
- PostgreSQL 与 Redis
- 仅体验 Web/API 时可以使用 SQLite

### 本地开发

```bash
cp .env.example .env
make install
make migrate
make dev-api
make dev-web
```

浏览器打开 `http://localhost:5173`。

需要运行完整链路时，另开终端执行：

```bash
make dev-bot
make dev-collector
make dev-worker
```

本地演示登录仅用于开发环境：

```dotenv
APP_ENV=development
DEMO_AUTH_ENABLED=true
VITE_DEMO_AUTH=true
DATABASE_URL=sqlite:///./relaydesk.db
SESSION_COOKIE_SECURE=false
```

### Docker Compose

```bash
cp .env.example .env
# 编辑 .env，填写 POSTGRES_PASSWORD、TELEGRAM_BOT_TOKEN 等配置

docker compose run --rm api alembic upgrade head
docker compose up --build
```

回环部署、自动 HTTPS 和备份说明见 `docker-compose.ip.yml`、`docker-compose.https.yml` 与 `infra/deploy/README.md`。

## ⚙️ 常用配置

完整配置见 `.env.example`。

| 类别 | 变量 |
| --- | --- |
| 基础 | `APP_ENV` · `DATABASE_URL` · `REDIS_URL` · `CORS_ORIGINS` · `SESSION_COOKIE_SECURE` |
| X 采集 | `X_COLLECTOR_PROVIDER` · `FXTWITTER_API_BASE_URL` · `X_RSS_URL_TEMPLATE` · `X_API_BEARER_TOKEN` |
| Telegram | `TELEGRAM_BOT_TOKEN` · `TELEGRAM_BOT_USERNAME` · `TELEGRAM_WEB_APP_URL` |
| 浏览器登录 | `TELEGRAM_LOGIN_CLIENT_ID` · `TELEGRAM_LOGIN_CLIENT_SECRET` · `TELEGRAM_LOGIN_REDIRECT_URI` |
| 队列与缓存 | `DELIVERY_QUEUE_STREAM` · `DELIVERY_WORKER_GROUP` · `MEDIA_CACHE_DIR` · `MEDIA_CACHE_MAX_BYTES` |

生产环境请启用 HTTPS、设置 `SESSION_COOKIE_SECURE=true`，并填写明确的 `CORS_ORIGINS`。

## 🤖 Bot 命令

```text
/start           查看工作空间状态
/connect         绑定频道并校验权限
/status          查看频道、规则和采集状态
/problems        查看异常频道
/delete_my_data  预览并删除个人数据
/help            查看帮助和面板入口
```

## 🔌 API 入口

- 健康检查：`/health/live` · `/health/ready`
- 系统状态：`/api/v1/system/status`
- 登录会话：`/api/v1/auth/*`
- 工作空间资源：`/api/v1/workspaces/{workspace_id}/*`
- 平台管理：`/api/v1/admin/*`

所有工作空间资源都会执行成员身份和角色校验。

## ✅ 测试

```bash
make check
```

也可以分别运行：

```bash
make test-api
make test-web
make lint
make typecheck
make build
```

## 🔐 安全边界

- 会话 Cookie 使用 `HttpOnly`，服务端只保存随机 Token 的 SHA-256 哈希。
- 写操作校验 `Origin` 并记录审计日志。
- Demo 登录仅在开发环境显式开启时注册。
- 默认 Compose 不向宿主机暴露 PostgreSQL 和 Redis 端口。
- 媒体下载校验域名、解析 IP、MIME、文件签名和大小，阻断内网探测。
- 不要提交 `.env`、数据库文件、会话 Cookie 或真实凭证。

## 📄 许可证

本项目使用 [MIT License](./LICENSE)。