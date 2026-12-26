//! 启动配置。先读环境变量，没有再读当前目录的 `.env`。

use std::{
    collections::HashMap,
    fmt,
    net::{IpAddr, SocketAddr},
    path::PathBuf,
    time::Duration,
};

use anyhow::{Context, Result, bail, ensure};

use crate::source::rss::check_template;

/// 机器人令牌。打印时只显示占位符，避免误入日志。
#[derive(Clone)]
pub struct Secret(String);

impl Secret {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("（已隐藏）")
    }
}

/// 陌生人首次使用前必须加入的频道和群聊。
#[derive(Clone, Debug, PartialEq)]
pub struct JoinGate {
    pub channel_id: i64,
    pub group_id: i64,
    pub channel_url: Option<String>,
    pub group_url: Option<String>,
}

/// 网页入口。没填网页地址就完全不启动，只用机器人私聊。
#[derive(Clone, Debug)]
pub struct WebConfig {
    /// 程序在本机监听的地址，由反向代理转发过来。
    pub listen: SocketAddr,
    /// 用户浏览器里看到的网址。
    pub url: String,
    /// 协议加域名，写操作只接受从这里发起的请求。
    pub origin: String,
    /// 网页文件所在目录。空表示只提供接口。
    pub directory: Option<PathBuf>,
    pub session_seconds: i64,
    /// Telegram 登录数据的有效期。
    pub login_seconds: i64,
}

#[derive(Clone, Debug)]
pub struct Config {
    pub web: Option<WebConfig>,
    pub bot_token: Secret,
    /// 运营者的 Telegram 数字编号，自动成为平台管理员。
    pub owner_id: i64,
    pub data_dir: PathBuf,
    pub join_gate: Option<JoinGate>,
    pub x_api_base: String,
    /// X 官方接口密钥。填了才启用，按量计费。
    pub x_api_token: Option<Secret>,
    /// 自建 RSS 的网址模板，按次序备用。
    pub x_feeds: Vec<Secret>,
    /// 读取故障时提醒谁。空表示不提醒。
    pub alert_recipients: Vec<i64>,
    pub poll_interval: Duration,
    /// 显式设置的间隔和按量计费来源都不缩短轮询周期。
    pub poll_floor: bool,
    pub translate_url: Option<url::Url>,
    pub capture: Option<crate::delivery::capture::Capture>,
    pub poll_gap: Duration,
    pub max_attempts: i64,
    pub retry_base_seconds: i64,
    pub cache_ttl: Duration,
    pub cache_max_bytes: u64,
    pub download_timeout: Duration,
}

impl Config {
    pub fn load() -> Result<Self> {
        let file = match std::fs::read_to_string(".env") {
            Ok(text) => parse_env(&text),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => HashMap::new(),
            Err(error) => return Err(error).context("无法读取 .env"),
        };
        Self::from_lookup(|key| std::env::var(key).ok().or_else(|| file.get(key).cloned()))
    }

    pub fn from_lookup(lookup: impl Fn(&str) -> Option<String>) -> Result<Self> {
        let get = |key: &str| lookup(key).map(|v| v.trim().to_owned()).filter(|v| !v.is_empty());
        let number = |key: &str, default: u64, low: u64, high: u64| -> Result<u64> {
            let Some(raw) = get(key) else { return Ok(default) };
            let value = raw.parse().with_context(|| format!("{key} 需要填整数"))?;
            ensure!((low..=high).contains(&value), "{key} 需在 {low} 到 {high} 之间");
            Ok(value)
        };

        let token = get("TELEGRAM_BOT_TOKEN").context("请在 .env 填写 TELEGRAM_BOT_TOKEN（机器人令牌）")?;
        let valid = token.split_once(':').is_some_and(|(id, key)| {
            id.len() >= 5
                && id.bytes().all(|b| b.is_ascii_digit())
                && key.len() >= 20
                && key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        });
        ensure!(valid, "TELEGRAM_BOT_TOKEN 格式不对，请从 BotFather 重新复制");

        let owner_id = get("PAPERVANE_OWNER_TELEGRAM_ID")
            .context("请在 .env 填写 PAPERVANE_OWNER_TELEGRAM_ID（你的 Telegram 数字编号）")?
            .parse::<i64>()
            .ok()
            .filter(|id| *id > 0)
            .context("PAPERVANE_OWNER_TELEGRAM_ID 需要填正整数")?;

        let x_api_base = get("FXTWITTER_API_BASE_URL")
            .unwrap_or_else(|| "https://api.fxtwitter.com".into())
            .trim_end_matches('/')
            .to_owned();
        let parsed = url::Url::parse(&x_api_base).context("FXTWITTER_API_BASE_URL 不是有效网址")?;
        ensure!(
            parsed.scheme() == "https" && parsed.username().is_empty() && parsed.query().is_none(),
            "FXTWITTER_API_BASE_URL 必须是 https 网址，且不能带账号或参数"
        );

        // 旧配置里写明只用 FxTwitter 的，尊重原来的选择。
        let only_default = get("X_COLLECTOR_PROVIDER").is_some_and(|v| v.eq_ignore_ascii_case("fxtwitter"));
        let x_api_token = get("X_API_BEARER_TOKEN").filter(|_| !only_default);
        ensure!(
            x_api_token.as_ref().is_none_or(|token| token.bytes().all(|b| b.is_ascii_graphic())),
            "X_API_BEARER_TOKEN 格式不对，请从 X 开发者后台重新复制"
        );
        let feeds = get("X_RSS_URL_TEMPLATE").filter(|_| !only_default).unwrap_or_default();
        let feeds: Vec<&str> = feeds.split_whitespace().collect();
        ensure!(
            feeds.len() <= 4 && feeds.iter().all(|feed| check_template(feed).is_some()),
            "X_RSS_URL_TEMPLATE 需是带 {{username}} 的网址，多个用空格隔开，最多 4 个"
        );

        let gap = match get("X_POLL_SOURCE_DELAY_SECONDS") {
            Some(raw) => raw.parse::<f64>().ok().filter(|v| (0.0..=60.0).contains(v)),
            None => Some(0.5),
        }
        .context("X_POLL_SOURCE_DELAY_SECONDS 需在 0 到 60 之间")?;

        let capture = get("PAPERVANE_CAPTURE_PYTHON")
            .map(|python| {
                let python = PathBuf::from(python);
                ensure!(
                    python.is_absolute() && python.is_file(),
                    "PAPERVANE_CAPTURE_PYTHON 请填可执行的 Python 解释器绝对路径"
                );
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    ensure!(
                        python.metadata()?.permissions().mode() & 0o111 != 0,
                        "PAPERVANE_CAPTURE_PYTHON 指向的文件没有执行权限"
                    );
                }
                let browsers = PathBuf::from(
                    get("PLAYWRIGHT_BROWSERS_PATH").context("开启截图还需填写 PLAYWRIGHT_BROWSERS_PATH")?,
                );
                ensure!(
                    browsers.is_absolute() && browsers.is_dir(),
                    "PLAYWRIGHT_BROWSERS_PATH 请填写浏览器所在目录的绝对路径"
                );
                Ok::<_, anyhow::Error>(crate::delivery::capture::Capture::new(python).with_browsers(browsers))
            })
            .transpose()?;
        let translate_url =
            get("PAPERVANE_TRANSLATE_URL").map(|raw| crate::translation::endpoint(&raw)).transpose()?;

        Ok(Self {
            poll_floor: get("X_POLL_INTERVAL_SECONDS").is_some() || x_api_token.is_some(),
            translate_url,
            capture,
            web: web(&get, &number)?,
            bot_token: Secret::new(token),
            owner_id,
            data_dir: get("PAPERVANE_DATA_DIR").unwrap_or_else(|| "data".into()).into(),
            join_gate: join_gate(&get)?,
            x_api_base,
            x_api_token: x_api_token.map(Secret::new),
            x_feeds: feeds.into_iter().map(Secret::new).collect(),
            alert_recipients: alert_recipients(&get, owner_id)?,
            poll_interval: Duration::from_secs(number("X_POLL_INTERVAL_SECONDS", 60, 15, 3600)?),
            poll_gap: Duration::from_secs_f64(gap),
            max_attempts: number("DELIVERY_WORKER_MAX_ATTEMPTS", 5, 1, 20)? as i64,
            retry_base_seconds: number("DELIVERY_WORKER_RETRY_BASE_SECONDS", 30, 1, 3600)? as i64,
            cache_ttl: Duration::from_secs(number("MEDIA_CACHE_TTL_SECONDS", 86_400, 60, 2_592_000)?),
            cache_max_bytes: number("MEDIA_CACHE_MAX_BYTES", 536_870_912, 1_000_000, 107_374_182_400)?,
            download_timeout: Duration::from_secs(number("MEDIA_DOWNLOAD_TIMEOUT_SECONDS", 60, 5, 170)?),
        })
    }
}

/// 默认提醒运营者。填了收件人就只发给他们。
fn alert_recipients(get: &impl Fn(&str) -> Option<String>, owner_id: i64) -> Result<Vec<i64>> {
    let switch = get("OPERATIONAL_ALERTS_ENABLED").unwrap_or_default().to_lowercase();
    if matches!(switch.as_str(), "false" | "0" | "no" | "off") {
        return Ok(Vec::new());
    }
    let Some(raw) = get("OPERATIONAL_ALERTS_RECIPIENT_IDS") else { return Ok(vec![owner_id]) };
    let ids: Option<Vec<i64>> =
        raw.split(',').map(|id| id.trim().parse().ok().filter(|id| *id > 0)).collect();
    ids.context("OPERATIONAL_ALERTS_RECIPIENT_IDS 需填 Telegram 数字编号，多个用英文逗号隔开")
}

fn web(
    get: &impl Fn(&str) -> Option<String>,
    number: &impl Fn(&str, u64, u64, u64) -> Result<u64>,
) -> Result<Option<WebConfig>> {
    let Some(address) = get("TELEGRAM_WEB_APP_URL") else { return Ok(None) };
    let url = url::Url::parse(&address).context("TELEGRAM_WEB_APP_URL 不是有效网址")?;
    let local = matches!(url.host_str(), Some("localhost" | "127.0.0.1"));
    ensure!(
        url.scheme() == "https" || (url.scheme() == "http" && local),
        "TELEGRAM_WEB_APP_URL 必须是 https 网址"
    );
    let host = get("API_HOST").unwrap_or_else(|| "127.0.0.1".into());
    let host = host.parse::<IpAddr>().context("API_HOST 需要填 IP 地址")?;
    Ok(Some(WebConfig {
        listen: SocketAddr::new(host, number("API_PORT", 8000, 1, 65_535)? as u16),
        origin: url.origin().ascii_serialization(),
        url: url.to_string(),
        directory: get("PAPERVANE_WEB_DIR").map(PathBuf::from),
        session_seconds: number("SESSION_TTL_SECONDS", 2_592_000, 300, 31_536_000)? as i64,
        login_seconds: number("TELEGRAM_INIT_DATA_MAX_AGE_SECONDS", 3600, 60, 86_400)? as i64,
    }))
}

fn join_gate(get: &impl Fn(&str) -> Option<String>) -> Result<Option<JoinGate>> {
    let chat = |key: &str| -> Result<Option<i64>> {
        let Some(raw) = get(key) else { return Ok(None) };
        match raw.parse::<i64>() {
            Ok(id) if id < 0 && id > -(1 << 52) => Ok(Some(id)),
            _ => bail!("{key} 请填写 Telegram 频道或群聊的负数编号"),
        }
    };
    let link = |key: &str| -> Result<Option<String>> {
        let Some(raw) = get(key) else { return Ok(None) };
        ensure!(raw.starts_with("https://t.me/+") && raw.len() > 18, "{key} 需以 https://t.me/+ 开头");
        Ok(Some(raw))
    };
    match (chat("TELEGRAM_REQUIRED_CHANNEL_ID")?, chat("TELEGRAM_REQUIRED_GROUP_ID")?) {
        (None, None) => Ok(None),
        (Some(channel_id), Some(group_id)) if channel_id != group_id => Ok(Some(JoinGate {
            channel_id,
            group_id,
            channel_url: link("TELEGRAM_REQUIRED_CHANNEL_URL")?,
            group_url: link("TELEGRAM_REQUIRED_GROUP_URL")?,
        })),
        _ => bail!("必加频道和群聊要同时填写，并且是两个不同的会话"),
    }
}

/// 只认「名称=值」，不执行任何内容。
fn parse_env(text: &str) -> HashMap<String, String> {
    text.trim_start_matches('\u{feff}')
        .lines()
        .filter_map(|line| {
            let line = line.trim();
            let (key, value) = line.strip_prefix("export ").unwrap_or(line).split_once('=')?;
            if key.starts_with('#') {
                return None;
            }
            let value = value.trim();
            let quoted = ['"', '\''].iter().find_map(|q| value.strip_prefix(*q)?.strip_suffix(*q));
            Some((key.trim().to_owned(), quoted.unwrap_or(value).to_owned()))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn load(extra: &[(&str, &str)]) -> Result<Config> {
        let mut values = HashMap::from([
            ("TELEGRAM_BOT_TOKEN", "12345:abcdefghijklmnopqrstuvwxyz"),
            ("PAPERVANE_OWNER_TELEGRAM_ID", "42"),
        ]);
        values.extend(extra.iter().copied());
        Config::from_lookup(|key| values.get(key).map(|v| v.to_string()))
    }

    #[test]
    fn 默认值可用且令牌不外露() {
        let config = load(&[]).unwrap();
        assert_eq!(config.x_api_base, "https://api.fxtwitter.com");
        assert!(config.join_gate.is_none() && config.web.is_none());
        let web = load(&[("TELEGRAM_WEB_APP_URL", "https://a.example/app")]).unwrap().web.unwrap();
        assert_eq!((web.origin.as_str(), web.listen.port()), ("https://a.example", 8000));
        assert!(!format!("{config:?}").contains("abcdef"));
    }

    #[test]
    fn 未授权不启用内容服务且付费或手动间隔不自动加速() {
        let normal = load(&[]).unwrap();
        assert!(normal.translate_url.is_none() && normal.capture.is_none() && !normal.poll_floor);
        assert!(load(&[("X_POLL_INTERVAL_SECONDS", "60")]).unwrap().poll_floor);
        assert!(load(&[("X_API_BEARER_TOKEN", "example")]).unwrap().poll_floor);
        assert!(
            !load(&[("X_COLLECTOR_PROVIDER", "fxtwitter"), ("X_API_BEARER_TOKEN", "example")])
                .unwrap()
                .poll_floor
        );
        for bad in [
            ("PAPERVANE_TRANSLATE_URL", "https://example.org/translate"),
            ("PAPERVANE_CAPTURE_PYTHON", "python"),
        ] {
            assert!(load(&[bad]).is_err());
        }
        let exe = std::env::current_exe().unwrap();
        let py = ("PAPERVANE_CAPTURE_PYTHON", exe.to_str().unwrap());
        assert!(load(&[py]).is_err());
        let browsers = ("PLAYWRIGHT_BROWSERS_PATH", exe.parent().unwrap().to_str().unwrap());
        let url = ("PAPERVANE_TRANSLATE_URL", "http://127.0.0.1:5000/translate");
        let configured = load(&[py, browsers, url]).unwrap();
        assert!(configured.capture.is_some() && configured.translate_url.is_some());
    }

    #[test]
    fn 拒绝有问题的配置() {
        for bad in [
            ("TELEGRAM_BOT_TOKEN", "bad"),
            ("PAPERVANE_OWNER_TELEGRAM_ID", "-1"),
            ("FXTWITTER_API_BASE_URL", "http://example.com"),
            ("X_POLL_INTERVAL_SECONDS", "1"),
            ("TELEGRAM_REQUIRED_CHANNEL_ID", "-1001"),
            ("TELEGRAM_WEB_APP_URL", "http://example.com"),
        ] {
            assert!(load(&[bad]).is_err(), "{bad:?}");
        }
        let gate = [("TELEGRAM_REQUIRED_CHANNEL_ID", "-1001"), ("TELEGRAM_REQUIRED_GROUP_ID", "-1002")];
        assert!(load(&gate).unwrap().join_gate.is_some());
    }

    #[test]
    fn 备用来源和提醒不填就保持原样() {
        let config = load(&[]).unwrap();
        assert!(config.x_api_token.is_none() && config.x_feeds.is_empty());
        assert_eq!(config.alert_recipients, [42]);

        let backup = [
            ("X_API_BEARER_TOKEN", "abcdef%3D"),
            (
                "X_RSS_URL_TEMPLATE",
                "http://127.0.0.1:1200/twitter/user/{username} https://a.example/{username}/rss",
            ),
        ];
        let config = load(&backup).unwrap();
        assert_eq!((config.x_api_token.is_some(), config.x_feeds.len()), (true, 2));
        assert!(!format!("{config:?}").contains("abcdef") && !format!("{config:?}").contains("1200"));

        let fixed = load(&[backup[0], backup[1], ("X_COLLECTOR_PROVIDER", "fxtwitter")]).unwrap();
        assert!(fixed.x_api_token.is_none() && fixed.x_feeds.is_empty());

        assert!(load(&[("OPERATIONAL_ALERTS_ENABLED", "false")]).unwrap().alert_recipients.is_empty());
        let named = load(&[("OPERATIONAL_ALERTS_RECIPIENT_IDS", "7, 8")]).unwrap();
        assert_eq!(named.alert_recipients, [7, 8]);
        for bad in [
            ("X_RSS_URL_TEMPLATE", "https://a.example/rss"),
            ("X_API_BEARER_TOKEN", "有 空格"),
            ("OPERATIONAL_ALERTS_RECIPIENT_IDS", "小林"),
        ] {
            assert!(load(&[bad]).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn 能读带引号和注释的文件() {
        let values = parse_env("# 注释=1\nA = \"x y\"\nexport B='z'\nC=1=2\n");
        assert_eq!(values["A"], "x y");
        assert_eq!(values["B"], "z");
        assert_eq!(values["C"], "1=2");
        assert_eq!(values.len(), 3);
    }
}
