# Papervane

Papervane 帮个人和团队跟踪公开 X 账号，按规则将新帖转发到 Telegram 频道。用户可以在 Telegram 私聊中管理转发，也可以在自己的服务器上独立搬运历史帖子。

**Rust 版实时转发正在开发中。** 请从[机器人操作指南](server/README.md#私聊操作)或[Linux 安装说明](package/安装说明.md)开始。下文的 Python 服务和历史搬运工具沿用原有部署方式。两版请勿同时接管同一个机器人。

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

## 开始使用

| 目标 | 第一步 |
| --- | --- |
| 实时转发 | 私聊机器人，按提示加入指定频道和群聊，绑定有发帖权限的频道，选择 X 账号并确认方向。[操作指南](docs/Telegram操作指南.md) |
| 自行部署 | 配置机器人和首位平台所有者。默认通过私聊控制，网页服务按需开启。[部署与升级](infra/deploy/README.md) |
| 搬运历史帖子 | 在自己的服务器配置独立 Bot，按北京时间选择日期，预览后从早到晚发布。[历史搬运](docs/历史搬运.md) |
| 离线体验 | 使用模拟频道和回执，无需真实令牌。[本机体验](docs/Telegram操作指南.md#没有机器人时在本机体验) |

**升级前请停机并备份。** 正式 Bot 需要配置必加频道和群聊，数据库需要迁移到 0026。旧任务的正文和附件无法确认授权来源时会隐藏，未发任务暂停，部分送达请人工核对。请先阅读[升级步骤](infra/deploy/README.md#备份升级和恢复)和[改动记录](CHANGELOG.md)。

## 核心能力

| 能力 | 说明 |
| --- | --- |
| 多源采集 | 支持 `fxtwitter`、RSS / RSSHub、X Filtered Stream，以及断线补偿 |
| 规则筛选 | 按工作空间和频道筛选原创、引用、转帖、回复、图片或视频 |
| 媒体处理 | 支持图片、视频、动图和多图相册，含 SSRF 校验与磁盘缓存 |
| 可靠投递 | Redis Streams、Consumer Group、超时回收与任务状态追踪 |
| 多工作空间 | `owner`、`admin`、`operator`、`viewer` 角色与服务端权限校验 |
| Telegram 集成 | 频道绑定、管理员验证、发信权限检查和定时巡检 |
| 安全默认 | HttpOnly 会话、Origin 校验、审计日志、白名单媒体下载 |

## 工作方式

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
- `bot` 提供私聊控制、频道绑定、转发日志与权限巡检
- `web` 提供 React 管理面板

## 快速开始

### 环境要求

- Python `3.12+`
- Node.js `>= 22.12`
- PostgreSQL 与 Redis
- 仅体验 Web/API 时可以使用 SQLite

### 本地开发

```bash
make install
make migrate
```

分别在两个终端运行 `make dev-api` 和 `make dev-web`，浏览器打开 `http://localhost:5173`。如果只想体验界面，可以直接运行 `python3.12 scripts/start_demo.py`。

运行完整链路前，请先在本机配置机器人、必加频道、群聊和 Redis。以下进程分别在单独的终端中启动。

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

正式部署请按[服务器部署说明](infra/deploy/README.md)配置。以下命令用于开发环境。

```bash
cp .env.example .env
# 编辑 .env，填写数据库口令、Bot 令牌、用户名及必加频道和群聊 ID

docker compose run --rm --build bootstrap alembic upgrade head
docker compose up --build
```

回环部署、自动 HTTPS 和备份说明见 `docker-compose.ip.yml`、`docker-compose.https.yml` 与 `infra/deploy/README.md`。

## 常用配置

完整配置见 `.env.example`。

| 类别 | 变量 |
| --- | --- |
| 基础 | `APP_ENV` · `DATABASE_URL` · `REDIS_URL` · `CORS_ORIGINS` · `SESSION_COOKIE_SECURE` |
| X 采集 | `X_COLLECTOR_PROVIDER` · `FXTWITTER_API_BASE_URL` · `X_RSS_URL_TEMPLATE` · `X_API_BEARER_TOKEN` |
| Telegram | `TELEGRAM_BOT_TOKEN` · `TELEGRAM_BOT_USERNAME` · `TELEGRAM_REQUIRED_CHANNEL_ID` · `TELEGRAM_REQUIRED_GROUP_ID` |
| 浏览器登录 | `TELEGRAM_LOGIN_CLIENT_ID` · `TELEGRAM_LOGIN_CLIENT_SECRET` · `TELEGRAM_LOGIN_REDIRECT_URI` |
| 队列与缓存 | `DELIVERY_QUEUE_STREAM` · `DELIVERY_WORKER_GROUP` · `MEDIA_CACHE_DIR` · `MEDIA_CACHE_MAX_BYTES` |

启用公网网页时请使用 HTTPS、设置 `SESSION_COOKIE_SECURE=true`，并填写明确的 `CORS_ORIGINS`。

## Telegram 私聊菜单

点击「开始」后，首页显示转发方向和日志。底部菜单管理账号、频道、工作空间、运行检查和其他设置。普通账号最多绑定 3 条线路，跨频道每 5 分钟发一帖，超出的帖子排队等待。同一个账号转发到两个频道占两条线路。平台管理员免除这些限制，仍需遵守 Telegram 限流。

日志中标为「待核对」的消息可能已部分送达，请先检查频道再决定是否重试。管理员授权密钥可授予完整平台权限，请仅发给可信人员。详见[使用指南](docs/Telegram操作指南.md)和[隐私与安全说明](docs/内容与隐私.md)。

## API 入口

- 健康检查：`/health/live` · `/health/ready`
- 系统状态：`/api/v1/system/status`
- 登录会话：`/api/v1/auth/*`
- 工作空间资源：`/api/v1/workspaces/{workspace_id}/*`
- 平台管理：`/api/v1/admin/*`

所有工作空间资源都会执行成员身份和角色校验。

## 测试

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

## 安全边界

- 会话 Cookie 使用 `HttpOnly`，服务端只保存随机 Token 的 SHA-256 哈希。
- 写操作校验 `Origin` 并记录审计日志。
- Demo 登录仅在开发环境显式开启时注册。
- 默认 Compose 不向宿主机暴露 PostgreSQL 和 Redis 端口。
- 媒体下载校验域名、解析 IP、MIME、文件签名和大小，阻断内网探测。
- 不要提交 `.env`、数据库文件、会话 Cookie 或真实凭证。

正在开发更省内存的 Rust 单程序后端，验收前不替换现有服务，进度与离线演示见 [server](server/README.md)，配套新网页见 [web](web/README.md)，安装与搬家见[安装说明](package/安装说明.md)。

## 来源

首次成员核验依据 [Telegram Bot API 的 getChatMember](https://core.telegram.org/bots/api#getchatmember) 和 [受限成员状态](https://core.telegram.org/bots/api#chatmemberrestricted) 实现。设计时参考了 [python-telegram-bot 社区讨论](https://github.com/python-telegram-bot/python-telegram-bot/discussions/2380)、[查询失败案例](https://github.com/tdlib/telegram-bot-api/issues/802)及[开源入群验证项目](https://github.com/viperadnan-git/force-subscribe-telegram-bot)。本项目独立实现，没有引入这些项目的代码或依赖。

历史分页设计参考 [X 全历史搜索接口](https://docs.x.com/x-api/posts/search-all-posts)、[Tweepy](https://github.com/tweepy/tweepy/blob/master/tweepy/client.py) 和[限流讨论](https://github.com/tweepy/tweepy/discussions/1820)。历史任务复用项目原有的采集和消息排版代码。

## 许可证

项目代码采用 [MIT](LICENSE) 许可。第三方资源沿用各自许可，见 [Adobe 字体及 OFL](apps/web/public/fonts/) 和 [Framework7 Icons、Phosphor Icons 声明](apps/web/public/licenses/)。Source Sans 3 拉丁字库与 [Fontsource 5.3.2](https://www.npmjs.com/package/@fontsource-variable/source-sans-3/v/5.3.2) 分发文件一致。构建后的网页依赖声明在 `dist/licenses/THIRD_PARTY_LICENSES.md`，分发时请一并保留。

X 和 Telegram 的名称及标志归各自权利人所有，仅用于标识接入的平台。本项目与这两个平台无官方关联。请只转发有权转载的内容。

## 开发记录

- 2026-12-26 · Rust 版修复采集断档、异常回执和跨空间日志问题，增加分级轮询、故障提醒、频道巡检和私聊运行状态。管理员可发放一次性授权码，用户可设置关键词和模板、预览和试发。普通翻译和公开帖截图需单独配置。验证使用模拟账号和本地服务，尚未验证真实 X、Telegram 或付费接口。
