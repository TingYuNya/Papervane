# Papervane

<p align="center">
  <img src="./assets/papervane-icon.svg" width="112" height="112" alt="Papervane icon">
</p>

<p align="center"><strong>Reliable X-to-Telegram delivery for teams and self-hosted workflows.</strong><br>
面向团队与自托管工作流的可靠 X 到 Telegram 内容投递服务。
</p>

<p align="center">
  <a href="#中文">中文</a> · <a href="#english">English</a>
</p>

Papervane 是一个自托管的 X（Twitter）到 Telegram 频道自动化转发与多工作空间管理服务。它支持从多个 X 来源采集内容，按工作空间和规则将内容投递到多个 Telegram 频道，并提供媒体处理、可靠队列、异常核对和细粒度权限控制。

Papervane is a self-hosted service for automating content delivery from X (Twitter) to Telegram channels across multiple workspaces. It collects posts from multiple X sources, routes them to Telegram channels according to workspace rules, and provides media processing, reliable delivery queues, exception review, and fine-grained access control.

## 中文

### 目录

- [核心特性](#核心特性)
- [系统架构](#系统架构)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [核心环境变量](#核心环境变量)
- [Telegram Bot 命令](#telegram-bot-命令)
- [API 概览](#api-概览)
- [测试与检查](#测试与检查)
- [安全默认与设计边界](#安全默认与设计边界)

### 核心特性

- **多模式 X 内容采集**
  - 默认使用免 X API 的 `fxtwitter` 模式，无需开发者凭证即可验证和轮询采集。
  - 支持自建 RSS / RSSHub 模板（`rss`），以及官方 X Filtered Stream 与断线时间线补偿（`x_api` / `auto`）。
  - 对同一公开 X 来源进行全局去重，通过工作空间订阅关系实现“一次采集，多频道扇出”。
- **规则与媒体处理**
  - 可按工作空间和目标频道配置转发规则，筛选原创、引用、转帖、回复，以及仅含图片或视频的内容。
  - 服务端校验并下载图片、视频、动图和多图相册，提供 SSRF 边界校验与磁盘缓存。长正文会自动拆分发送。
  - 支持“自动合并”和“正文优先”两种消息布局。任务入队时会保存配置快照，后续修改设置不会影响在途任务。
- **可靠投递与防重复**
  - 数据库使用 `X Post + Telegram Channel` 唯一约束去重。投递通过 Redis Streams 与 Consumer Group 异步消费，并使用 `XAUTOCLAIM` 恢复超时未确认任务。
  - 任务状态包括 `queued`、`processing`、`sent`、`failed`、`skipped` 和 `uncertain`。结果未知的任务会进入 `uncertain`，需要管理员人工核对后再处理，避免盲目重复发送。
- **多工作空间与细粒度权限**
  - 支持平台所有者，以及工作空间 `owner`、`admin`、`operator`、`viewer` 角色。所有权限在服务端强制校验，跨工作空间资源统一返回 `404`。
  - 支持平台所有者发放限时空间开通码、空间管理员使用一次性邀请码邀请成员、所有权转移和用户自助删除数据。
- **Telegram 频道绑定与巡检**
  - 通过 `/connect` 使用 Telegram 官方 `request_chat` 流程绑定频道，服务端再次调用 `getChat` 和 `getChatMember` 核验管理员身份及 Bot 发信权限。
  - 通过 `my_chat_member` 事件和定时巡检感知权限变化。权限丢失时会自动标记异常并暂停相关规则，减少静默丢消息。
- **Web 管理面板**
  - 使用 React 19、TypeScript 和 Vite 构建，支持桌面端与移动端自适应布局，并跟随系统切换浅色和深色主题。
  - 支持 Telegram Mini App `initData` HMAC 登录、普通浏览器 Telegram OIDC 登录（PKCE），以及仅限本地开发环境使用的 Demo 登录。

### 系统架构

```text
X Sources (fxtwitter / RSS / X Filtered Stream)
        |
        v
   [collector]  --->  PostgreSQL (Sources, Rules, Posts, DeliveryTasks)
        |
        v
  Redis Streams --->  [worker]  --->  Telegram Bot API (Channels)
                                           ^
   [web (React)] <---> [api (FastAPI)] ----+
                           ^
                         [bot] (Channel Binding & Permission Checks)
                    [notifications] (Optional Operational Alerts)
```

### 目录结构

```text
alembic/                  Alembic 数据库迁移脚本
apps/
  api/                     FastAPI 接口、认证授权、数据模型与后端测试
  bot/                     Telegram Bot 命令、频道绑定与权限巡检
  collector/               X 来源校验、内容采集、断线补偿与队列入队
  worker/                  Redis Consumer Group、媒体缓存与 Telegram 投递
  notifications/           可选运营与频道告警进程（默认关闭）
  web/                     React + TypeScript + Vite 管理面板与前端测试
infra/
  deploy/                  部署校验脚本、PostgreSQL/SQLite 备份脚本与反向代理配置
  docker/                  Python 后端基础镜像定义
  nginx/                   生产 Web 容器 Nginx 配置
scripts/                  SQLite 到 PostgreSQL 迁移工具
docker-compose.yml        本地完整开发编排
docker-compose.ip.yml     服务器回环部署编排
docker-compose.https.yml  Caddy 自动 HTTPS 叠加编排
```

### 快速开始

#### 环境要求

- Python `3.12+`
- Node.js `>= 22.12`
- PostgreSQL 与 Redis
- 本地仅体验 Web/API 时，也可以使用 SQLite

#### 1. 本地开发（Demo 演示模式）

```bash
cp .env.example .env
make install
```

如需在本地浏览器体验完整界面，可在 `.env` 中启用开发环境 Demo 登录。生产环境默认禁止该功能。

```dotenv
APP_ENV=development
DEMO_AUTH_ENABLED=true
VITE_DEMO_AUTH=true
DATABASE_URL=sqlite:///./relaydesk.db
SESSION_COOKIE_SECURE=false
```

执行数据库迁移并启动前后端服务：

```bash
make migrate
make dev-api
make dev-web
```

访问 `http://localhost:5173`，点击进入本地演示工作空间。Demo 登录会在数据库中创建真实用户、个人工作空间和服务端 HttpOnly 会话。

如需同时运行采集、投递和 Bot 进程，请先准备 Redis 与对应凭证：

```bash
make dev-bot
make dev-collector
make dev-worker
```

#### 2. Docker Compose 部署

复制配置模板并填写强随机数据库密码。`POSTGRES_PASSWORD` 不提供默认值。

```bash
cp .env.example .env
# 编辑 .env，设置 POSTGRES_PASSWORD、TELEGRAM_BOT_TOKEN 等配置
```

显式执行一次数据库迁移，再启动服务。应用进程不会在启动时自动建表。

```bash
docker compose run --rm api alembic upgrade head
docker compose up --build
```

如需单机回环安全部署，仅监听 `127.0.0.1:8080`，请结合 SSH 隧道或前置反向代理，并参考 `docker-compose.ip.yml`、`docker-compose.https.yml` 和 `infra/deploy/README.md`。

### 核心环境变量

完整配置项与默认值见 `.env.example`。

| 分类 | 关键变量 | 说明 |
| --- | --- | --- |
| 基础与会话 | `APP_ENV`, `CORS_ORIGINS`, `DATABASE_URL`, `REDIS_URL`, `SESSION_COOKIE_SECURE` | 生产环境应启用 HTTPS、设置 `SESSION_COOKIE_SECURE=true`，并配置明确来源的 `CORS_ORIGINS` |
| X 内容采集 | `X_COLLECTOR_PROVIDER`, `FXTWITTER_API_BASE_URL`, `X_RSS_URL_TEMPLATE`, `X_API_BEARER_TOKEN`, `CREDENTIAL_ENCRYPTION_KEY` | 支持 `fxtwitter`（默认免 API）、`rss`、`x_api`、`auto` 四种模式 |
| Telegram 身份与 Bot | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEB_APP_URL`, `TELEGRAM_SHARED_WORKSPACE_OWNER_ID` | 配置 Bot 凭证、Mini App 地址及可选共享工作空间所有者 ID |
| 浏览器 OIDC 登录 | `TELEGRAM_LOGIN_CLIENT_ID`, `TELEGRAM_LOGIN_CLIENT_SECRET`, `TELEGRAM_LOGIN_REDIRECT_URI` | 可选，用于普通浏览器登录。三项需同时配置，并配合 HTTPS 使用 |
| 队列与媒体缓存 | `DELIVERY_QUEUE_STREAM`, `DELIVERY_WORKER_GROUP`, `DELIVERY_WORKER_RECLAIM_IDLE_MS`, `MEDIA_CACHE_DIR`, `MEDIA_CACHE_MAX_BYTES` | 控制投递队列名称、超时回收窗口和媒体本地磁盘缓存上限 |
| 主动告警（可选） | `OPERATIONAL_ALERTS_ENABLED`, `CHANNEL_ALERTS_ENABLED`, `OPERATIONAL_ALERTS_RECIPIENT_IDS` | 默认关闭，需配合 `notifications` 进程启用 |

### Telegram Bot 命令

启动 Bot 进程后，可在私聊中使用以下命令：

```text
/start           初始化或读取当前工作空间，并查看状态摘要
/connect         选择目标 Telegram 频道，执行管理员与发信权限校验
/status          查看频道、转发规则与采集状态
/problems        列出待验证或权限丢失的异常频道
/delete_my_data  预览个人数据删除范围，并通过一次性确认码执行删除
/help            查看命令说明与管理面板入口
```

### API 概览

- 健康与状态：`GET /health/live`、`GET /health/ready`、`GET /api/v1/system/status`
- 认证会话：`GET /api/v1/auth/methods`、`POST /api/v1/auth/telegram/mini-app`、`POST /api/v1/auth/telegram/browser/start`、`GET /api/v1/auth/me`、`POST /api/v1/auth/logout`
- 工作空间资源（均带成员身份与角色校验）
  - `/api/v1/workspaces/{workspace_id}/channels`，包括 `/details`、`/disconnect`、`/avatar`
  - `/api/v1/workspaces/{workspace_id}/x-sources`，包括 `/verify`、`/unfollow`、`/avatar`
  - `/api/v1/workspaces/{workspace_id}/subscriptions`，用于规则管理与筛选配置
  - `/api/v1/workspaces/{workspace_id}/deliveries/page` 与 `/deliveries/{delivery_id}/review`，用于游标分页查询、人工裁决与安全重试
  - `/api/v1/workspaces/{workspace_id}/settings`、`/template`、`/members`、`/invitations`、`/metrics`
- 平台管理（仅平台所有者）
  - `/api/v1/admin/overview`、`/api/v1/admin/resources/{kind}`、`/api/v1/admin/access`、`/api/v1/admin/telemetry`

### 测试与检查

运行完整的前后端验证门禁：

```bash
make check
```

也可以按模块执行：

```bash
make test-api    # 后端 pytest 单元测试与集成测试
make test-web    # 前端 Vitest 单元测试
make lint        # 前端 ESLint 检查
make typecheck   # 前端 TypeScript 类型检查
make build       # 前端 Vite 生产构建
```

### 安全默认与设计边界

- 服务端只保存高熵随机会话 Token 的 SHA-256 哈希，Cookie 强制使用 `HttpOnly`。所有资源写操作校验 `Origin` 并记录审计日志。
- Demo 登录端点仅在 `APP_ENV=development` 且 `DEMO_AUTH_ENABLED=true` 时注册，否则返回 `404`。回环部署脚本默认拒绝“公网监听 + Demo 登录”的组合。
- PostgreSQL 与 Redis 在默认 Compose 编排中不会向宿主机暴露端口，也不内置弱默认密码。
- 媒体下载仅接受白名单域名，并校验解析 IP、MIME 类型、文件签名和体积上限，阻断内网地址探测。
- 严禁将 `.env`、`.env.ip`、数据库文件、会话 Cookie 或任何真实凭证提交到代码仓库。

## English

### Contents

- [Key Features](#key-features)
- [Architecture](#architecture)
- [Project Structure](#project-structure)
- [Quick Start](#quick-start)
- [Core Environment Variables](#core-environment-variables)
- [Telegram Bot Commands](#telegram-bot-commands)
- [API Overview](#api-overview)
- [Testing and Checks](#testing-and-checks)
- [Secure Defaults and Design Boundaries](#secure-defaults-and-design-boundaries)

### Key Features

- **Multiple X collection modes**
  - Uses the API-free `fxtwitter` mode by default, so polling and verification can work without developer credentials.
  - Supports custom RSS / RSSHub templates (`rss`), plus the official X Filtered Stream with disconnected-timeline backfill (`x_api` / `auto`).
  - Deduplicates the same public X source globally and fans one collected post out to multiple channels through workspace subscriptions.
- **Flexible rules and media processing**
  - Configure forwarding rules per workspace and target channel. Filter original posts, quotes, reposts, replies, or posts containing only images or videos.
  - Validate and download images, videos, GIFs, and multi-image albums on the server, with SSRF boundary checks and disk caching. Long text is split automatically.
  - Choose between “auto merge” and “text first” message layouts. A task snapshot is stored when it enters the queue, so later setting changes do not alter in-flight tasks.
- **Reliable delivery state machine**
  - Enforces uniqueness at the database layer with `X Post + Telegram Channel`. Delivery is processed asynchronously through Redis Streams and Consumer Groups, with `XAUTOCLAIM` for timed-out pending tasks.
  - Tracks `queued`, `processing`, `sent`, `failed`, `skipped`, and `uncertain` states. Unknown outcomes enter `uncertain` and require administrator review before another action, preventing blind duplicate delivery.
- **Multi-workspace access control**
  - Supports platform owners and workspace roles including `owner`, `admin`, `operator`, and `viewer`. Permissions are enforced server-side, and cross-workspace resources consistently return `404`.
  - Platform owners can issue time-limited workspace activation codes. Workspace administrators can invite members with one-time invitation codes. Ownership transfer and self-service data deletion are supported.
- **Telegram channel binding and health checks**
  - Binds channels through `/connect` and Telegram’s official `request_chat` flow. The server then calls `getChat` and `getChatMember` to verify administrator identity and bot posting permission.
  - Detects permission changes through `my_chat_member` updates and scheduled checks. Affected channels are marked as problematic and related rules are paused to reduce silent message loss.
- **Web administration panel**
  - Built with React 19, TypeScript, and Vite. The interface adapts to desktop and mobile layouts and follows the system light or dark theme.
  - Supports Telegram Mini App `initData` HMAC login, Telegram OIDC login in regular browsers with PKCE, and a Demo login available only in local development.

### Architecture

```text
X Sources (fxtwitter / RSS / X Filtered Stream)
        |
        v
   [collector]  --->  PostgreSQL (Sources, Rules, Posts, DeliveryTasks)
        |
        v
  Redis Streams --->  [worker]  --->  Telegram Bot API (Channels)
                                           ^
   [web (React)] <---> [api (FastAPI)] ----+
                           ^
                         [bot] (Channel Binding & Permission Checks)
                    [notifications] (Optional Operational Alerts)
```

### Project Structure

```text
alembic/                  Alembic database migrations
apps/
  api/                     FastAPI API, authentication, authorization, models, and backend tests
  bot/                     Telegram Bot commands, channel binding, and permission checks
  collector/               X source validation, content collection, backfill, and queue ingestion
  worker/                  Redis Consumer Group, media cache, and Telegram delivery
  notifications/           Optional operations and channel alert process, disabled by default
  web/                     React + TypeScript + Vite administration panel and frontend tests
infra/
  deploy/                  Deployment checks, PostgreSQL/SQLite backup scripts, and reverse-proxy configuration
  docker/                  Base image definitions for the Python backend
  nginx/                   Nginx configuration for the production web container
scripts/                  SQLite-to-PostgreSQL migration utilities
docker-compose.yml        Full local development stack
docker-compose.ip.yml     Loopback-only server deployment stack
docker-compose.https.yml  Caddy automatic HTTPS overlay
```

### Quick Start

#### Requirements

- Python `3.12+`
- Node.js `>= 22.12`
- PostgreSQL and Redis
- SQLite can be used for a local Web/API-only evaluation

#### 1. Local development with Demo mode

```bash
cp .env.example .env
make install
```

To try the full interface in a local browser, enable development Demo login in `.env`. This feature is disabled in production by default.

```dotenv
APP_ENV=development
DEMO_AUTH_ENABLED=true
VITE_DEMO_AUTH=true
DATABASE_URL=sqlite:///./relaydesk.db
SESSION_COOKIE_SECURE=false
```

Run the database migration and start the API and web services:

```bash
make migrate
make dev-api
make dev-web
```

Open `http://localhost:5173` and enter the local demo workspace. Demo login creates a real user, a personal workspace, and a server-side HttpOnly session in the database.

To run the collector, delivery worker, and Bot processes as well, prepare Redis and the required credentials first:

```bash
make dev-bot
make dev-collector
make dev-worker
```

#### 2. Docker Compose deployment

Copy the configuration template and set a strong random database password. `POSTGRES_PASSWORD` has no default value.

```bash
cp .env.example .env
# Edit .env and set POSTGRES_PASSWORD, TELEGRAM_BOT_TOKEN, and other values
```

Run the database migration explicitly before starting the services. Application processes do not create tables automatically at startup.

```bash
docker compose run --rm api alembic upgrade head
docker compose up --build
```

For a secure single-host loopback deployment that listens only on `127.0.0.1:8080`, use an SSH tunnel or a front reverse proxy and consult `docker-compose.ip.yml`, `docker-compose.https.yml`, and `infra/deploy/README.md`.

### Core Environment Variables

See `.env.example` for the complete list and default values.

| Category | Key variables | Description |
| --- | --- | --- |
| Base and sessions | `APP_ENV`, `CORS_ORIGINS`, `DATABASE_URL`, `REDIS_URL`, `SESSION_COOKIE_SECURE` | Production should use HTTPS, set `SESSION_COOKIE_SECURE=true`, and define explicit `CORS_ORIGINS` values |
| X collection | `X_COLLECTOR_PROVIDER`, `FXTWITTER_API_BASE_URL`, `X_RSS_URL_TEMPLATE`, `X_API_BEARER_TOKEN`, `CREDENTIAL_ENCRYPTION_KEY` | Supports `fxtwitter` (API-free by default), `rss`, `x_api`, and `auto` |
| Telegram identity and Bot | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEB_APP_URL`, `TELEGRAM_SHARED_WORKSPACE_OWNER_ID` | Configure Bot credentials, the Mini App URL, and an optional shared workspace owner ID |
| Browser OIDC login | `TELEGRAM_LOGIN_CLIENT_ID`, `TELEGRAM_LOGIN_CLIENT_SECRET`, `TELEGRAM_LOGIN_REDIRECT_URI` | Optional regular-browser login. All three values are required and should be used with HTTPS |
| Queue and media cache | `DELIVERY_QUEUE_STREAM`, `DELIVERY_WORKER_GROUP`, `DELIVERY_WORKER_RECLAIM_IDLE_MS`, `MEDIA_CACHE_DIR`, `MEDIA_CACHE_MAX_BYTES` | Configure the delivery stream, reclaim window, and local media cache limit |
| Operational alerts | `OPERATIONAL_ALERTS_ENABLED`, `CHANNEL_ALERTS_ENABLED`, `OPERATIONAL_ALERTS_RECIPIENT_IDS` | Disabled by default and requires the `notifications` process |

### Telegram Bot Commands

After starting the Bot process, use these commands in a private chat:

```text
/start           Initialize or read the current workspace and show a status summary
/connect         Select a Telegram channel and verify admin and posting permissions
/status          Show channels, forwarding rules, and collection status
/problems        List channels awaiting verification or affected by lost permissions
/delete_my_data  Preview personal data deletion and confirm it with a one-time code
/help            Show command help and the administration panel entry point
```

### API Overview

- Health and status: `GET /health/live`, `GET /health/ready`, `GET /api/v1/system/status`
- Authentication sessions: `GET /api/v1/auth/methods`, `POST /api/v1/auth/telegram/mini-app`, `POST /api/v1/auth/telegram/browser/start`, `GET /api/v1/auth/me`, `POST /api/v1/auth/logout`
- Workspace resources, all protected by membership and role checks
  - `/api/v1/workspaces/{workspace_id}/channels`, including `/details`, `/disconnect`, and `/avatar`
  - `/api/v1/workspaces/{workspace_id}/x-sources`, including `/verify`, `/unfollow`, and `/avatar`
  - `/api/v1/workspaces/{workspace_id}/subscriptions` for rule management and filters
  - `/api/v1/workspaces/{workspace_id}/deliveries/page` and `/deliveries/{delivery_id}/review` for cursor pagination, manual decisions, and safe retries
  - `/api/v1/workspaces/{workspace_id}/settings`, `/template`, `/members`, `/invitations`, and `/metrics`
- Platform administration, available only to platform owners
  - `/api/v1/admin/overview`, `/api/v1/admin/resources/{kind}`, `/api/v1/admin/access`, and `/api/v1/admin/telemetry`

### Testing and Checks

Run the complete frontend and backend verification gate:

```bash
make check
```

Or run checks by module:

```bash
make test-api    # Backend pytest unit and integration tests
make test-web    # Frontend Vitest unit tests
make lint        # Frontend ESLint checks
make typecheck   # Frontend TypeScript type checks
make build       # Frontend Vite production build
```

### Secure Defaults and Design Boundaries

- The server stores only SHA-256 hashes of high-entropy random session tokens. Cookies are forced to `HttpOnly`. All resource write operations validate `Origin` and write audit logs.
- Demo login endpoints are registered only when `APP_ENV=development` and `DEMO_AUTH_ENABLED=true`. Otherwise they return `404`. Loopback deployment scripts reject the combination of public listening and Demo login by default.
- PostgreSQL and Redis are not exposed on host ports in the default Compose stack, and no weak default password is included.
- Media downloads accept only allowlisted domains and validate resolved IPs, MIME types, file signatures, and size limits to block internal network probing.
- Never commit `.env`, `.env.ip`, database files, session cookies, or real credentials to the repository.
