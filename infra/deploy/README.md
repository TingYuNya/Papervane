# Papervane 服务器部署

默认只通过 Telegram 私聊操作。机器人主动向 Telegram 获取消息，内部直接调用管理功能。无需域名、证书或公网入站端口，也不启动网页和独立 API 服务。[返回使用指南](../../README.md)

## 1　准备

准备一台常开的 Linux 主机、Docker Engine 和 Compose v2 或更新版本、Python 3.12，以及 BotFather 创建的机器人用户名和令牌。主机需要能访问 Telegram 和采集源。如已在其他地方用同一机器人收消息，切换前先停止旧实例，确认不再有其他长轮询或 webhook 接收更新。

请核对 `TELEGRAM_BOT_USERNAME` 和令牌属于同一个机器人。频道新帖会在「在 X 查看原帖」右侧显示这个公开用户名，读者点击后可打开私聊。更名后同步更新本机配置并重新部署 API、Bot 和 worker，重新创建尚未发送的试发预览。

以下命令均在仓库根目录执行。已有服务器请先看下方升级与恢复章节。

### 先设置必加频道和群聊

把同一个 Bot 设为两处的管理员，按 [Telegram 官方说明](https://core.telegram.org/bots/api#getchatmember)确保能查询其他用户的成员状态。核验入群无需授予删帖、封禁或发布权限。转发目标频道仍需另行授予发布权限。

首次部署由下方配置助手询问。升级已有服务时，请先在原 `.env.ip` 补齐设置并重新检查。开发编排使用 `.env`。缺少两项 ID 中的任何一项，正式机器人均不会启动。用户在 Telegram 私聊中无需输入这些配置。

| 仅运营者填写 | 填写内容 |
|---|---|
| `TELEGRAM_REQUIRED_CHANNEL_ID` | 必加频道的负数 Telegram 聊天 ID |
| `TELEGRAM_REQUIRED_GROUP_ID` | 必加群或超级群的负数聊天 ID，需与上方不同 |
| `TELEGRAM_REQUIRED_CHANNEL_URL` | 公开频道留空。私有频道填该频道的有效邀请链接，格式以 `https://t.me/+` 开头 |
| `TELEGRAM_REQUIRED_GROUP_URL` | 公开群留空。私有群填该群自己的有效邀请链接，格式同上 |

公开会话使用 Telegram 返回的用户名生成链接。私有链接会发给待加入的用户，部署前需核对指向、期限和审批设置。实际核验依据数字 ID。若缺少链接、没有管理员权限、会话类型错误或查询失败，未验证用户无法进入。审批申请获批后再按验证按钮。

```sh
python3 -m infra.deploy.prepare_env
./infra/deploy/deploy-ip.sh .env.ip --check
```

第一行询问机器人用户名、必加频道与群聊 ID、本人 Telegram 数字 ID、两处私有邀请链接及机器人令牌。本人数字 ID 可回车跳过，邀请链接和令牌隐藏输入。数据库口令、队列口令和加密密钥随机生成，写入仅本人能读写的本机 `.env.ip`，已有文件不会被覆盖。第二行只检查本地配置，看到「服务器部署配置检查通过」再继续。

如需手动设置，从空白 [.env.ip.example](../../.env.ip.example) 复制一份并将权限设为 600。配置只留本机。请单独安全备份 `CREDENTIAL_ENCRYPTION_KEY`。已有数据库必须沿用原口令和密钥，丢失密钥将无法解密原空间的 X 凭据。不要把完整环境文件、编排渲染结果、令牌或数据库发给他人。

## 2　启动和首次授权

```sh
./infra/deploy/deploy-ip.sh .env.ip --start
```

只有明确加上 `--start` 才会启动机器人、采集和投递。旧的 `START_RUNTIME` 环境变量不再生效。脚本先构建镜像、准备 PostgreSQL 和 Redis、升级数据库，再按配置启动服务。开启提醒时，通知容器会随 Docker 重启恢复。关闭提醒后重新执行带 `--start` 的命令，会单独停止原通知容器。只检查或准备数据库时不会切换通知状态。

核对服务列表没有对外映射端口。机器人启动时会清理旧版注册的私聊命令。打开私聊点「开始」，检查输入框下方的常用按钮和消息内的控制页，真实采集、排队和发帖还要单独验证。

首次部署都需要执行下面的所有者初始化命令。若之前留空了数字 ID，先在自己机器人的私聊点「开始」→「更多功能」→「我的资料与隐私」，把返回的本人数字 ID 写到本机 `.env.ip` 的 `PAPERVANE_OWNER_TELEGRAM_ID`。核对无误后执行一次。

```sh
./infra/deploy/deploy-ip.sh .env.ip --confirm-owner
```

此命令只初始化首位平台所有者及工作空间。不会把第一位登录者设为管理员，不覆盖已有的其他所有者。初始化成功后清空文件中的该 ID，回私聊点「主菜单」。命令拒绝演示身份和有歧义的归属。

## 公开帖子截图自检

Bot、API、worker 使用非 root 的截图镜像，含 Chromium、Playwright、中文与表情字体。部署主机需支持 Chromium 沙箱。可在项目根目录执行以下离线页面自检。镜像构建需下载依赖，运行自检时关闭网络，不挂载服务配置。

```sh
docker build --target capture -f infra/docker/python.Dockerfile -t papervane-capture-check .
docker run --rm -i --init --network none --cap-drop ALL --security-opt no-new-privileges:true --shm-size 256m -v /var/cache/relaydesk-media papervane-capture-check python - < infra/docker/check_capture.py
```

如果浏览器无法启动，核查宿主机是否支持无特权用户命名空间以及容器策略，参见 [Playwright 官方部署说明](https://playwright.dev/python/docs/docker#crawling-and-scraping)和 [Docker seccomp](https://docs.docker.com/engine/security/seccomp/)。不要禁用沙箱或使用特权容器。自检失败时，依赖截图的帖子会被记录并跳过。通过自检仅证明本机能够截图，真实 X 页面仍可能要求登录或无法加载。

## 3　验收上线

1. 新用户在私聊中按提示加入频道及群聊，点「✅ 验证加入」。核验通过自动建立独立空间。已有用户保留原角色。成员邀请码仅用于加入其他团队，另开空间仍可使用开通码。
2. 在独立测试频道给机器人发帖权限，在私聊「主菜单」核对空间，点「频道管理」→「绑定频道」并选择频道。添加有权转载的公开账号，创建规则并运行。等待新帖，核实「转发日志」和频道内容一致。仅在允许发布的测试频道确认试发。
3. 检查「X 账号」有无断档或限流提示。在「转发日志」核对失败、跳过和待核对任务。再绑定正式频道、设置收件人和备份。不要将本地模拟的结果当作真实平台回执。

## 采集与提醒

在服务器本机 `.env.ip` 修改后，重新执行检查和启动命令。冲突的终端变量会被拒绝，避免换错机器人、管理员或计费方式。

| X_COLLECTOR_PROVIDER | 行为 |
| --- | --- |
| 留空或 `fxtwitter` | 默认 FxTwitter 公开轮询。填入 `X_RSS_URL_TEMPLATE` 后，网络错误、限流、服务错误或部分查无账号的情况可改读备用源。不会绕过明确拒绝访问的账号。 |
| `rss` | 只用 RSS 或 Atom。未填写模板时使用 FxTwitter 的公开订阅地址，与 FxTwitter 主站并非独立容灾。 |
| `x_api` | 由运营者在服务器配置各空间的官方 Bearer Token。使用官方流和时间线补偿，需要相应权限，可能产生费用。 |
| `auto` | 有本地可解密且校验一致的空间凭据时走官方接口，其余走公开源。官方接口拒绝已配置的凭据时，先处理凭据或限额问题。不能保证每次官方错误都自动转到公开源。 |

- 只有需要官方采集的空间才填写 `PAPERVANE_WORKSPACE_TOKENS`。在服务器本机 `.env.ip` 中写单行 JSON 对象，键为工作空间 UUID，值为对应令牌，键和值各用双引号，整个对象外加一对英文单引号。每个空间只填一次，令牌不可跨空间复用。重新检查并启动后，只有 Bot 容器能读取这项配置。不要在 Telegram 聊天中粘贴令牌。
- 空间管理员在私聊中选择目标空间，进入「运行检查」→「采集与诊断」→「X 凭据」→「载入本机凭据」。尚未预设时可在这里查看完整空间编号。配置好后核对并确认载入，空间会在数据库中保存加密副本。可移除本机配置中的对应条目并重新启动，已保存的副本仍然生效。如要停用，另在机器人里删除空间凭据，必要时到 X 撤销令牌。
- 独立备用可接运营者自建的 Nitter 订阅或兼容服务。模板的路径或查询部分含 `{username}`，例如 `https://feeds.example.org/{username}/rss`。这是示意域名，需换成自己的可达地址。优先 HTTPS。内网服务应只在可信网络使用，容器中的 localhost 指向容器自身。不要把密钥嵌在 URL 中。
- 公共源默认每轮结束后等待约 60 秒，规则多时一轮会更长。可调整 `X_POLL_INTERVAL_SECONDS` 和 `X_COMPENSATION_MAX_PAGES`。平台级 `X_API_BEARER_TOKEN` 不会替代工作空间的采集授权。外部用量查询默认关闭。需要查询时先配置该平台凭据，再把 `X_USAGE_ENABLED` 设为 true。
- 主动提醒默认关闭。需要时设置 `OPERATIONAL_ALERTS_ENABLED` 为 true，把已私聊机器人的平台管理员数字 ID 填进 `OPERATIONAL_ALERTS_RECIPIENT_IDS`，多位用英文逗号分开。频道权限和无效来源提醒还需把 `CHANNEL_ALERTS_ENABLED` 设为 true，并在频道设置里核对接收人。仅需频道提醒时可开启这两个开关并留空平台接收人。启用后到「运行与告警」→「通知记录」核对最近检查时间和收件人资格。
- 采集限时默认每个来源 75 秒。单条内容解析 5 秒，发送任务 180 秒。可调整 `COLLECTOR_SOURCE_TIMEOUT_SECONDS` 和 `DELIVERY_TASK_TIMEOUT_SECONDS`。单项超时的处理见[异常与隐私说明](../../docs/内容与隐私.md)。

## 备份、升级和恢复

升级已有系统前先安排停机，停止旧版写入和发送，保留原数据库与密钥。数据库与队列沿用原卷。截图容器使用新的 `delivery_media_cache` 卷，原 `media_cache` 卷保留，不自动清理。迁移 0024 新增授权、发送冷却和截图标记，原平台所有者保留，已有规则筛选不变。主动降到 0023 会删除这批新增数据，升级前须完成备份。切勿删除卷来处理升级问题。

本版实时服务需要迁移至 **0026** 后再启动。不要混跑新旧采集器、发送进程、Bot 和网页服务。先安排待发任务清空，核对所有部分送达记录，再停机备份。迁移前后分别核对各状态条数、频道和 Telegram 回执。历史搬运的 SQLite 在用户自己的服务器上单独备份和升级。

- 0026 保留旧帖子记录和回执。旧版本没有记录正文来源，旧内容默认隐藏。原排队任务列在「跳过」中，提示来源未核实。只有原关注关系及规则仍匹配、从未尝试发送、没有回执或人工操作的任务才能在同帖重新采集后恢复。重采不会主动回退已有采集进度。
- 处理中及排队但已有发送证据的任务改为「待核对」。未发送的试发预览过期，发送中的试发需核对。旧日志没有完整分段证据，不得据此推断全部送达。
- 存在投递、授权或限流记录时禁止直接降级。恢复须使用升级前备份，在隔离库中对账，保持旧队列和发送进程关闭，防止重放。不要让旧读端展示新库中的内容。

旧规则沿用升级前的补采起点，不自动补发升级前已错过的帖子。使用 PostgreSQL 时公开来源最多并发读取 4 个账号，仍按配置间隔启动，SQLite 维持串行。额度耗尽时未读账号在下一轮优先，轮换位置只保存在采集进程内。

**旧网页不会因切换模式自动关闭。** 在修改原配置前，用原项目名和原环境文件停止旧服务，保留数据库供备份。旧 HTTPS 部署可用下列命令。若原来只用本机网页，去掉第二个 `-f` 及其文件名和 `caddy`。另行检查外部反向代理、站点端口及 BotFather 中的旧 Mini App 入口。

```sh
docker compose --env-file .env.ip -f docker-compose.ip.yml -f docker-compose.https.yml --profile web --profile notifications stop caddy web api bot collector worker notifications
```

确认停机后执行备份。

```sh
python3 -m infra.deploy.backup_postgres
```

默认写入 `backups/postgres`，包含数据库归档与校验清单。默认保留期 7 天，后续成功备份会清理超期的本工具有效备份。归档含明文业务数据，另行加密并保存在受限位置。脚本本身不安排定时任务。旧服务器的 systemd 样例保留历史服务名，安装前核对工作目录。

- **从旧版升级**　先备份，再运行下方只准备数据库的命令。0022 加入视频筛选、缺口状态、转帖归属及内容保护。0023 根据旧演示会话或登录审计记录隔离身份，保留数据，撤销相关会话和未使用授权。关联平台所有者时会中止。请在离线副本确认真实归属，确保独立真实所有者已接管，解除旧演示身份的管理权限后再升级。标记已被清除的账号需人工核对。降级不会自动恢复这些旧授权。
- **从 SQLite 导入**　先制作一致性备份，不能只复制正在写入的主文件。把副本放进 `import/relaydesk.db`，仅在空目标库第一次准备时在命令前加 `IMPORT_SQLITE=true`。导入会核对结构、版本、行数，非空目标库会被拒绝。导入结束后取消这一选项。

切换到纯 Bot 前，先清空旧配置中的 `SITE_DOMAIN`、`TELEGRAM_WEB_APP_URL`、三项 `TELEGRAM_LOGIN_`、`APP_ENV`、`CORS_ORIGINS` 和 `SESSION_COOKIE_SECURE`，取消外部的 `COMPOSE_PROFILES`。保留原加密密钥、数据库和队列设置。运行下列命令，核对迁移无误后再用带 `--start` 的命令启动。

```sh
./infra/deploy/deploy-ip.sh .env.ip
```

**兼容旧网页**　仅需回环地址和 SSH 隧道时，在环境文件名后加 `--web`。需保留旧 HTTPS 站点时，在环境文件名后加 `--https`，例如 `./infra/deploy/deploy-ip.sh .env.ip --https --check`。启动和首次授权也要加相同参数。新建旧版 HTTPS 配置用 `python3 -m infra.deploy.prepare_env --https`，需要指向服务器的域名并开放 80、443。独立浏览器登录需另配 Telegram Login 的 Client ID、Secret 和同域回调 `/api/v1/auth/telegram/browser/callback`，三项同时填写。

开发用的 `docker-compose.yml` 读取本地 `.env`。首次启动前用 `docker compose run --rm --build bootstrap alembic upgrade head` 准备数据库，再用 `docker compose up --build` 启动。调试旧网页时改用 `docker compose --profile web up --build`，仅映射到回环地址。开发环境需先配置并开启提醒，再用 `docker compose --profile notifications up --build` 运行通知服务。关闭时执行 `docker compose --profile notifications stop notifications`，清空提醒开关后重新启动其他服务。

**恢复演练**只使用可信、已核对来源和校验清单的备份。把下方的「备份子目录」换成实际目录，选择一个尚不存在的数据库名。

```sh
python3 -m infra.deploy.restore_postgres backups/postgres/备份子目录 --database papervane_restore --confirm
```

脚本建新库，不覆盖现有库，也不切换线上流量。先在隔离环境核对成员、规则、任务和解密结果。切换前停止旧进程，确认恢复点之后已经发送的消息，隔离旧队列，避免旧任务重放。再把本机 `POSTGRES_DB` 指向核实过的新库，运行迁移和启动。保留原库、原镜像和独立备份用于回退。

## 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 没有管理员入口 | 在「更多功能」→「我的资料与隐私」核对数字 ID 和初始化结果，再点「主菜单」。 |
| 点击按钮提示无法核对私聊身份 | 保持 [Telegram 按钮回调模式](https://core.telegram.org/bots/api#setmysettings) `callback_query_mode` 为 `default`。机器人需要核对发件人、私聊和原菜单，收到只有内联编号的回调会拒绝操作。改好后重新点「主菜单」。 |
| 解析到了不允许访问的地址 | 服务器 DNS 或代理是否把公共域名解析成私网或保留地址。修正解析或配置可达的独立源，保留地址与证书校验。 |
| 上游 429、5xx、空时间线或历史不完整 | 查看账号可见性及原站状态，等待限流解除，核对备用订阅是否真的包含该账号、回复和所需历史。 |
| 转发未到或部分到达 | 检查频道权限和规则运行状态，按「转发日志」中的结果核对。遇到结果未知，先检查频道，不要连续点击重发。 |
| 需要查看跳过记录 | 在运营者的本机查看采集、发送、Bot 容器日志，搜索 `event=skip`，按阶段与原因归类。不要将未经检查的整段日志公开。 |
