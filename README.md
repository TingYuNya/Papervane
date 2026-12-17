# Papervane

Papervane 是一个自托管的 X（Twitter）到 Telegram 频道自动化转发与多工作空间管理服务。系统支持单次采集、多频道按规则扇出投递，内置完整的内容筛选、媒体服务端处理、幂等队列、人工异常核对与多角色权限控制。

## 核心特性

- **多模式 X 内容采集**
  - 默认内置免 X API 模式（`fxtwitter`），无需开发者凭证即可开箱验证与轮询采集。
  - 支持自建 RSS / RSSHub 模板（`rss`）以及官方 X Filtered Stream + 断线时间线补偿（`x_api` / `auto`）。
  - 同一公开 X 来源在全局去重，通过工作空间订阅关系实现「一次采集、多频道扇出」。
- **灵活的规则与媒体处理**
  - 按工作空间与目标频道配置转发规则，支持原创、引用、转帖、回复及仅含图片/视频筛选。
  - 服务端校验并下载图片、视频、动图与多图相册，内置 SSRF 边界校验与磁盘缓存；长正文自动拆分发送。
  - 支持「自动合并」与「正文优先」两种消息布局，并在入队时保存快照，修改设置不影响在途任务。
- **可靠投递状态机与防重复边界**
  - 数据库层以 `X Post + Telegram Channel` 唯一约束去重，通过 Redis Streams + Consumer Group 异步消费，结合 `XAUTOCLAIM` 恢复超时未确认任务。
  - 区分 `queued`、`processing`、`sent`、`failed`、`skipped` 与 `uncertain` 状态；网络异常或结果未知任务进入 `uncertain`，禁止自动盲目重发，须经管理员人工核对后处理。
- **多工作空间与细粒度权限**
  - 支持平台所有者、工作空间 `owner`、`admin`、`operator`、`viewer` 角色分层与服务端强校验，跨工作空间资源统一返回 `404`。
  - 支持平台所有者发放限时空间开通码、空间管理员通过单次邀请码邀请成员、所有权转移及用户自助数据删除。
- **Telegram Bot 频道绑定与巡检**
  - 通过 `/connect` 使用 Telegram 官方 `request_chat` 流程绑定频道，服务端二次调用 `getChat` 与 `getChatMember` 核验管理员身份与 Bot 发信权限。
  - 通过 `my_chat_member` 事件与定时巡检感知权限丢失，自动标记异常并暂停关联规则，避免静默丢消息。
- **Web 管理面板**
  - 基于 React 19 + TypeScript + Vite 构建，提供桌面端与移动端自适应布局及浅色/深色系统主题跟随。
  - 支持 Telegram Mini App `initData` HMAC 登录、普通浏览器 Telegram OIDC 登录（PKCE）以及仅限本地开发环境的 Demo 登录。

## 系统架构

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

## 目录结构

```text
alembic/             Alembic 数据库迁移脚本
apps/
  api/               FastAPI 接口、认证授权、数据模型与后端测试
  bot/               Telegram Bot 命令、频道绑定与权限巡检
  collector/         X 来源校验、内容采集、断线补偿与队列入队
  worker/            Redis Consumer Group、媒体缓存与 Telegram 投递
  notifications/     可选独立运营与频道告警进程（默认关闭）
  web/               React + TypeScript + Vite 管理面板与前端测试
infra/
  deploy/            部署校验脚本、PostgreSQL/SQLite 备份脚本与反向代理配置
  docker/            Python 后端基础镜像定义
  nginx/             生产 Web 容器 Nginx 配置
scripts/             SQLite 到 PostgreSQL 迁移工具
docker-compose.yml   本地完整开发编排
docker-compose.ip.yml    服务器回环部署编排
docker-compose.https.yml Caddy 自动 HTTPS 叠加编排
```

## 快速开始

### 环境要求

- Python `3.12+`
- Node.js `>= 22.12`
- PostgreSQL 与 Redis（本地体验 Web/API 也可使用 SQLite）

### 1. 本地开发（Demo 演示模式）

克隆仓库并安装依赖：

```bash
cp .env.example .env
make install
```

如需在本地浏览器快速体验完整界面，可在 `.env` 中启用开发环境 Demo 登录（生产环境默认禁止）：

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

浏览器访问 `http://localhost:5173`，点击进入本地演示工作空间即可。Demo 登录会在数据库中创建真实用户、个人工作空间与服务端 HttpOnly 会话。

如需同时运行采集、投递与 Bot 进程（需准备 Redis 与对应凭证）：

```bash
make dev-bot
make dev-collector
make dev-worker
```

### 2. Docker Compose 部署

复制配置模板并填写强随机数据库密码（`POSTGRES_PASSWORD` 不提供默认值）：

```bash
cp .env.example .env
# 编辑 .env，设置 POSTGRES_PASSWORD、TELEGRAM_BOT_TOKEN 等配置
```

显式执行一次数据库迁移后再启动服务（应用进程不会在启动时自动建表）：

```bash
docker compose run --rm api alembic upgrade head
docker compose up --build
```

如需单机回环安全部署（仅监听 `127.0.0.1:8080`，配合 SSH 隧道或前置反向代理），请参考 `docker-compose.ip.yml`、`docker-compose.https.yml` 与 `infra/deploy/README.md`。

## 核心环境变量

完整配置项与默认值见 `.env.example`：

| 分类 | 关键变量 | 说明 |
| --- | --- | --- |
| 基础与会话 | `APP_ENV`, `CORS_ORIGINS`, `DATABASE_URL`, `REDIS_URL`, `SESSION_COOKIE_SECURE` | 生产环境需启用 HTTPS、`SESSION_COOKIE_SECURE=true` 与明确来源的 `CORS_ORIGINS` |
| X 内容采集 | `X_COLLECTOR_PROVIDER`, `FXTWITTER_API_BASE_URL`, `X_RSS_URL_TEMPLATE`, `X_API_BEARER_TOKEN`, `CREDENTIAL_ENCRYPTION_KEY` | 支持 `fxtwitter`（默认免 API）、`rss`、`x_api`、`auto` 四种模式 |
| Telegram 身份与 Bot | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEB_APP_URL`, `TELEGRAM_SHARED_WORKSPACE_OWNER_ID` | 配置 Bot 凭证、Mini App 地址及可选共享工作空间所有者 ID |
| 浏览器 OIDC 登录 | `TELEGRAM_LOGIN_CLIENT_ID`, `TELEGRAM_LOGIN_CLIENT_SECRET`, `TELEGRAM_LOGIN_REDIRECT_URI` | 可选，用于普通浏览器登录，须三项同时配置且配合 HTTPS |
| 队列与媒体缓存 | `DELIVERY_QUEUE_STREAM`, `DELIVERY_WORKER_GROUP`, `DELIVERY_WORKER_RECLAIM_IDLE_MS`, `MEDIA_CACHE_DIR`, `MEDIA_CACHE_MAX_BYTES` | 控制投递队列名称、超时回收窗口与媒体本地磁盘缓存上限 |
| 主动告警（可选） | `OPERATIONAL_ALERTS_ENABLED`, `CHANNEL_ALERTS_ENABLED`, `OPERATIONAL_ALERTS_RECIPIENT_IDS` | 默认关闭，需配合 `notifications` 进程启用 |

## Telegram Bot 命令

启动 Bot 进程后，可在私聊中使用以下命令：

```text
/start           初始化或读取当前工作空间并查看状态摘要
/connect         选择目标 Telegram 频道并执行服务端管理员与发信权限校验
/status          查看频道、转发规则与采集状态
/problems        列出待验证或权限丢失的异常频道
/delete_my_data  预览个人数据删除范围并通过一次性确认码执行删除
/help            查看命令说明与管理面板入口
```

## 常用 API 概览

- 健康与状态：`GET /health/live`、`GET /health/ready`、`GET /api/v1/system/status`
- 认证会话：`GET /api/v1/auth/methods`、`POST /api/v1/auth/telegram/mini-app`、`POST /api/v1/auth/telegram/browser/start`、`GET /api/v1/auth/me`、`POST /api/v1/auth/logout`
- 工作空间资源（均带成员身份与角色校验）：
  - `/api/v1/workspaces/{workspace_id}/channels`（含 `/details`、`/disconnect`、`/avatar`）
  - `/api/v1/workspaces/{workspace_id}/x-sources`（含 `/verify`、`/unfollow`、`/avatar`）
  - `/api/v1/workspaces/{workspace_id}/subscriptions`（规则管理与筛选配置）
  - `/api/v1/workspaces/{workspace_id}/deliveries/page` 与 `/deliveries/{delivery_id}/review`（游标分页查询与人工裁决/安全重试）
  - `/api/v1/workspaces/{workspace_id}/settings`、`/template`、`/members`、`/invitations`、`/metrics`
- 平台管理（仅平台所有者）：`/api/v1/admin/overview`、`/api/v1/admin/resources/{kind}`、`/api/v1/admin/access`、`/api/v1/admin/telemetry`

## 测试与检查

运行完整前后端验证门禁：

```bash
make check
```

或按模块单独执行：

```bash
make test-api    # 后端 pytest 单元测试与集成测试
make test-web    # 前端 Vitest 单元测试
make lint        # 前端 ESLint 检查
make typecheck   # 前端 TypeScript 类型检查
make build       # 前端 Vite 生产构建
```

## 安全默认与设计边界

- 服务端仅保存高熵随机会话 Token 的 SHA-256 哈希，Cookie 强制 `HttpOnly`；所有资源写操作校验 `Origin` 并记录审计日志。
- Demo 登录端点仅在 `APP_ENV=development` 且 `DEMO_AUTH_ENABLED=true` 时注册，否则返回 `404`；回环部署脚本默认拒绝「公网监听 + Demo 登录」组合。
- PostgreSQL 与 Redis 在默认 Compose 编排中不向宿主机暴露端口，且不内置弱默认密码。
- 媒体下载仅接受白名单域名并校验解析 IP、MIME 类型、文件签名与体积上限，阻断内网地址探测。
- 严禁将 `.env`、`.env.ip`、数据库文件、会话 Cookie 或任何真实凭证提交至代码仓库。
