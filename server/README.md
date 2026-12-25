# Papervane 后端（Rust）

给 Telegram 频道管理员自己部署用的后端。一个程序、一个数据文件，在机器人私聊里就能完成全部日常管理，网页是可选附加项：不填网页地址就完全不启动。

> 开发中。请勿用它替换正在运行的旧版。

## 先看效果

离线演示，不联网，也不需要账号：

1. 安装 [Rust](https://rustup.rs)（1.91 或更新）。
2. 在本目录执行 `cargo run -- demo`。
3. 屏幕会依次显示绑定频道、添加账号、建规则、收到新帖和断网后的处理。

想试网页，先在 [web](../web/README.md) 目录构建一次，再执行 `cargo run -- demo web ../web/dist`，打开屏幕上给出的本机网址。

## 装到服务器

见[安装说明](../package/安装说明.md)。一个安装包，安装时选「只用机器人私聊」或「再加网页」，也能搬入旧版数据。自己打包：在仓库根目录执行 `bash package/pack.sh`。

## 结构

| 模块 | 负责什么 |
| --- | --- |
| `config` `clock` `logging` | 配置、时间、日志。日志不含正文、网址和令牌 |
| `store` | 单个数据文件，兼作发送队列。表结构与旧版同名同列，`import` 负责搬入旧版数据 |
| `source` | 读取 X 公开内容，出错时换备用来源，整理成可转发的正文 |
| `collector` | 定时采集、补漏、去重，按规则排队 |
| `alerts` | 读取 X 持续出错时私聊提醒管理员 |
| `rules` | 帖子筛选、3 条线路名额 |
| `delivery` | 排版、附件、发送间隔、投递与回执 |
| `telegram` | 机器人接口，分清「没发出」「被拒收」「结果不明」 |
| `manage` | 日常管理操作，私聊和网页共用，两边规则一致 |
| `web` | 网页接口与网页文件，可关闭 |
| `bot` | 私聊菜单、绑定频道、准入与防刷 |
| `app` | 装配各个循环，处理启动与停机 |
| `demo` | 假的 X 和 Telegram，供演示与闭环测试共用 |

## 几条不能破的规矩

- 结果不明的消息只能由人核对，程序绝不自动重发。
- 每收到一段回执，先落盘，再发下一段。
- 读取位置只在确认没有缺口时前移，重复的帖子靠去重挡住。
- 同一数据目录只允许一个进程。
- 数据表只增不改。
- 网页写操作只接受从本站网址发起的请求，每次都重新核对登录和角色。

## 配置

写在运行目录的 `.env`，变量名见根目录 `.env.example`。必填两项：`TELEGRAM_BOT_TOKEN` 和 `PAPERVANE_OWNER_TELEGRAM_ID`。数据默认放在 `data`，可用 `PAPERVANE_DATA_DIR` 更改。

要开网页，再填 `TELEGRAM_WEB_APP_URL`（用户打开的 https 网址）。程序只在本机 `API_HOST`:`API_PORT` 监听，默认 `127.0.0.1:8000`，由反向代理转发。`PAPERVANE_WEB_DIR` 填网页文件目录，不填则只提供接口。

### 备用来源（可选）

默认只用免费的 FxTwitter。它出错时，按下面的次序换用填好的备用来源，都不填就和原来一样。

| 次序 | 变量 | 说明 |
| --- | --- | --- |
| 1 | 无需填写 | FxTwitter，免费 |
| 2 | `X_API_BEARER_TOKEN` | X 官方接口，**按读到的条数计费**，只在 FxTwitter 出错时使用 |
| 3 | `X_RSS_URL_TEMPLATE` | 自建的 RSSHub、Nitter 或 XCancel 网址，用户名处写 `{username}`。多个用空格隔开，最多 4 个 |

- 官方接口读得完整，会推进读取位置。RSS 只有近期内容，可能漏掉回复，所以只先把帖子送出去，等前两个来源恢复后再补齐，不会重复发送。
- 公共的 nitter.net 和 xcancel.com 已停止服务，RSS 需要自己搭建。
- `X_COLLECTOR_PROVIDER` 填 `fxtwitter` 时忽略备用来源。
- 时间线说「没有这个账号」时会再查账号资料。资料还在就当作接口故障，很快重试，反复查不到才提示账号可能已改名或注销。

### 故障提醒

读取 X 持续出错约 15 分钟以上，机器人会私聊提醒运营者，恢复后再说一声。密钥失效会在当轮提醒。两次提醒至少隔 30 分钟。

- `OPERATIONAL_ALERTS_RECIPIENT_IDS`：改为提醒这些人，填 Telegram 数字编号，用英文逗号隔开。每个人都要先给机器人发过 `/start`。
- `OPERATIONAL_ALERTS_ENABLED` 填 `false` 关闭提醒。

## 检查

```
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo test
cargo test --test live_x -- --ignored   # 联网只读，核对 X 公开接口格式
```

## 与旧版的差别

- 连不上 Telegram 且确定没发出时，会等待后重试，旧版直接跳过。发送前准备超时也一样。
- 遇到无法正常呈现的帖子，发文字和原帖链接，不再截图。
- 网页接口沿用旧版的路径和字段。目前包含登录、空间、概览、频道、X 账号、规则、效果预览和转发记录。
- 暂不含：浏览器扫码登录、X 实时推送流、试发、团队邀请与开通码、管理员私钥、平台管理与完整的运营告警、个人数据删除、定期巡检频道权限。

## 来源

行为依据本仓库的 Python 实现移植。多来源回退与故障提醒的思路参考了 [V Push](https://github.com/icekale/vpush)（MIT）和 [RSS to Telegram Bot](https://github.com/Rongronggg9/RSS-to-Telegram-Bot)（AGPL-3.0），没有使用它们的代码。公开内容由 [FxEmbed](https://github.com/FxEmbed/FxEmbed) 的公共接口提供。
