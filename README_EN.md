# Papervane

Papervane routes new posts from public X accounts to Telegram channels. Manage forwarding in Telegram or run an independent history importer on your own server.

<p align="center">
  <img src="./assets/papervane-icon.svg" width="96" height="96" alt="Papervane">
</p>

<p align="center">
  <strong>Automated X → Telegram content delivery</strong><br>
  Collect from X and reliably route posts to multiple Telegram channels.
</p>

<p align="center">
  <a href="./README.md">中文</a> ·
  <a href="./DESIGN.md">Design system</a> ·
  <a href="https://github.com/TingYuNya/Papervane/issues">Report an issue</a>
</p>

## Getting started

- **Live forwarding** — Open a private chat with the bot, join the required channel and group, connect a channel where you can publish, choose an X account and confirm the route.
- **Self-hosting** — Configure your bot and initialize the first platform owner. The web panel is optional. See the [deployment guide](infra/deploy/README.md).
- **History import** — Use your own server and bots. Select dates in Beijing time, preview the results and publish oldest first. See the [history guide](docs/历史搬运.md).
- **Local demo** — Run `python3.12 scripts/start_demo.py` with Node.js 22.12+ and npm installed. It uses simulated channels and receipts.

**Before upgrading**, stop all services, back up your database and keys, configure both required chats and migrate to revision 0026. Older tasks with unverified content are held for a fresh, authorized read. Check partially delivered posts in the destination channel before taking action. See the [change log](CHANGELOG.md).

## What it does

| Capability | Details |
| --- | --- |
| Multi-source collection | `fxtwitter`, RSS / RSSHub, X Filtered Stream, and disconnected-timeline backfill |
| Rule-based routing | Filter originals, quotes, reposts, replies, images, or videos per workspace and channel |
| Media processing | Images, videos, GIFs, and albums with SSRF checks and disk caching |
| Reliable delivery | Redis Streams, Consumer Groups, reclaiming, and delivery state tracking |
| Multi-workspace access | `owner`, `admin`, `operator`, and `viewer` roles enforced server-side |
| Telegram integration | Channel binding, admin verification, posting permission checks, and health checks |
| Secure defaults | HttpOnly sessions, Origin checks, audit logs, and allowlisted media downloads |

## How it works

```text
X / RSS
   │
   ▼
collector ──► PostgreSQL ──► Redis Streams ──► worker ──► Telegram
                  ▲              ▲
              web / API          bot
```

- `collector` collects, deduplicates, and creates delivery tasks
- `api` handles authentication, workspaces, and resource management
- `worker` processes media and calls the Telegram Bot API
- `bot` handles private menus, channel binding, delivery logs and permission checks
- `web` provides the React administration panel

## Quick start

### Requirements

- Python `3.12+`
- Node.js `>= 22.12`
- PostgreSQL and Redis
- SQLite is enough for a local Web/API-only evaluation

### Local development

```bash
make install
make migrate
```

Run `make dev-api` and `make dev-web` in separate terminals. Open `http://localhost:5173` in a browser.

Configure the bot, required channel and group, and Redis before starting these processes in separate terminals.

```bash
make dev-bot
make dev-collector
make dev-worker
```

Demo login is for local development only:

```dotenv
APP_ENV=development
DEMO_AUTH_ENABLED=true
VITE_DEMO_AUTH=true
DATABASE_URL=sqlite:///./relaydesk.db
SESSION_COOKIE_SECURE=false
```

### Docker Compose

Follow the [deployment guide](infra/deploy/README.md) for production. These commands are for development.

```bash
cp .env.example .env
# Edit .env and set the database password, bot token, bot username and both required chat IDs

docker compose run --rm --build bootstrap alembic upgrade head
docker compose up --build
```

See `docker-compose.ip.yml`, `docker-compose.https.yml`, and `infra/deploy/README.md` for loopback deployment, automatic HTTPS, and backup guidance.

## Configuration

See `.env.example` for all variables.

| Category | Variables |
| --- | --- |
| Base | `APP_ENV` · `DATABASE_URL` · `REDIS_URL` · `CORS_ORIGINS` · `SESSION_COOKIE_SECURE` |
| X collection | `X_COLLECTOR_PROVIDER` · `FXTWITTER_API_BASE_URL` · `X_RSS_URL_TEMPLATE` · `X_API_BEARER_TOKEN` |
| Telegram | `TELEGRAM_BOT_TOKEN` · `TELEGRAM_BOT_USERNAME` · `TELEGRAM_REQUIRED_CHANNEL_ID` · `TELEGRAM_REQUIRED_GROUP_ID` |
| Browser login | `TELEGRAM_LOGIN_CLIENT_ID` · `TELEGRAM_LOGIN_CLIENT_SECRET` · `TELEGRAM_LOGIN_REDIRECT_URI` |
| Queue and cache | `DELIVERY_QUEUE_STREAM` · `DELIVERY_WORKER_GROUP` · `MEDIA_CACHE_DIR` · `MEDIA_CACHE_MAX_BYTES` |

For a public web deployment, use HTTPS, set `SESSION_COOKIE_SECURE=true`, and define explicit `CORS_ORIGINS` values.

## Telegram menus

Tap Start to set up forwarding and inspect delivery logs. The keyboard opens accounts, channels, workspaces, diagnostics and settings. A standard user can bind three account-to-channel routes and forward one post every five minutes across channels. Additional posts wait in the queue. Platform admins are exempt from these limits. Telegram rate limits still apply.

Check the destination before retrying an uncertain delivery. A partial message may already have arrived. Only trusted operators should receive admin keys, which grant full platform permissions. See [privacy and security](docs/内容与隐私.md).

## API entry points

- Health checks: `/health/live` · `/health/ready`
- System status: `/api/v1/system/status`
- Authentication: `/api/v1/auth/*`
- Workspace resources: `/api/v1/workspaces/{workspace_id}/*`
- Platform administration: `/api/v1/admin/*`

All workspace resources enforce membership and role checks.

## Testing

```bash
make check
```

Individual checks are also available:

```bash
make test-api
make test-web
make lint
make typecheck
make build
```

## Security boundaries

- Session cookies are `HttpOnly`; the server stores only SHA-256 hashes of random session tokens.
- Write operations validate `Origin` and produce audit logs.
- Demo login is registered only when explicitly enabled in development.
- PostgreSQL and Redis are not exposed on host ports in the default Compose stack.
- Media downloads validate domains, resolved IPs, MIME types, file signatures, and size limits to block internal network probing.
- Never commit `.env`, database files, session cookies, or real credentials.

## License

This project is licensed under the [MIT License](./LICENSE).
