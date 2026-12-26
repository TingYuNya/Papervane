//! Telegram 机器人接口。
//!
//! 最要紧的是分清三种失败，因为它决定能不能重发：
//! - `NotSent`：请求没送出去，可以放心重试。
//! - `Rejected`：Telegram 明确拒收，频道里没有这条消息。
//! - `Unknown`：送出后没等到可信答复，消息可能已经发出，绝不能自动重发。

use std::{
    fs::File,
    io::{Seek, SeekFrom},
    sync::Arc,
    time::Duration,
};

use reqwest::{
    Body, Client, StatusCode, header,
    multipart::{Form, Part},
    redirect::Policy,
};
use serde_json::{Map, Value};

use crate::{Fut, config::Secret};

const MAX_RESPONSE: usize = 16 * 1024 * 1024;

/// 待上传的本地文件。`field` 是请求里引用它的名字。
#[derive(Clone, Debug)]
pub struct Upload {
    pub field: String,
    pub file: Arc<File>,
    pub name: String,
    pub mime: &'static str,
    pub size: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reason {
    /// 机器人没有这个会话的权限。
    Permission,
    /// 文字内容本身不被接受。
    Content,
    Other,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TelegramError {
    NotSent,
    Rejected { code: i64, reason: Reason, retry_after: Option<i64> },
    Unknown { status: Option<u16> },
}

impl TelegramError {
    pub fn code(&self) -> Option<i64> {
        match self {
            Self::Rejected { code, .. } => Some(*code),
            _ => None,
        }
    }
}

pub type Reply = Result<Value, TelegramError>;

pub trait Telegram: Send + Sync {
    /// `params` 必须是 JSON 对象。
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply>;
}

pub struct BotApi {
    client: Client,
    base: String,
    token: Secret,
}

impl BotApi {
    /// 仅供隔离示例调用，不从运行配置读取覆盖地址。禁止代理或跳转到外部服务。
    pub fn loopback(token: Secret, addr: std::net::SocketAddr) -> anyhow::Result<Self> {
        anyhow::ensure!(addr.ip().is_loopback() && addr.port() != 0, "测试台必须在本机运行");
        let client = Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .connect_timeout(Duration::from_secs(2))
            .build()?;
        Ok(Self { client, base: format!("http://{addr}"), token })
    }

    pub fn new(token: Secret) -> reqwest::Result<Self> {
        let client = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            .redirect(Policy::none())
            .pool_max_idle_per_host(2)
            .pool_idle_timeout(Duration::from_secs(50))
            .build()?;
        Ok(Self { client, base: "https://api.telegram.org".into(), token })
    }

    async fn request(&self, method: &str, params: Value, uploads: Vec<Upload>) -> Reply {
        let seconds = match method {
            "getUpdates" => 45,
            _ if uploads.is_empty() => 20,
            _ => 150,
        };
        let url = format!("{}/bot{}/{method}", self.base, self.token.expose());
        let request = self.client.post(url).timeout(Duration::from_secs(seconds));
        let request = if uploads.is_empty() {
            request.header(header::CONTENT_TYPE, "application/json").body(params.to_string())
        } else {
            request.multipart(form(params, uploads).map_err(|_| TelegramError::NotSent)?)
        };
        // reqwest 的错误信息带网址，网址里有令牌，所以只取分类，不记录原文。
        let mut response = request.send().await.map_err(|error| {
            if error.is_connect() || error.is_builder() {
                TelegramError::NotSent
            } else {
                TelegramError::Unknown { status: None }
            }
        })?;
        let status = response.status();
        let mut body = Vec::new();
        while let Ok(Some(chunk)) = response.chunk().await {
            if body.len() + chunk.len() > MAX_RESPONSE {
                break;
            }
            body.extend_from_slice(&chunk);
        }
        interpret(method, status, &body)
    }
}

impl Telegram for BotApi {
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
        Box::pin(self.request(method, params, uploads))
    }
}

fn form(params: Value, uploads: Vec<Upload>) -> anyhow::Result<Form> {
    let Value::Object(params) = params else { anyhow::bail!("参数必须是对象") };
    let mut form = Form::new();
    for (name, value) in params {
        let value = match value {
            Value::String(text) => text,
            other => other.to_string(),
        };
        form = form.text(name, value);
    }
    for upload in uploads {
        // 边读边传，大视频不整个装进内存。
        let mut file = upload.file.try_clone()?;
        file.seek(SeekFrom::Start(0))?;
        let body = Body::from(tokio::fs::File::from_std(file));
        let part =
            Part::stream_with_length(body, upload.size).file_name(upload.name).mime_str(upload.mime)?;
        form = form.part(upload.field, part);
    }
    Ok(form)
}

fn interpret(method: &str, status: StatusCode, body: &[u8]) -> Reply {
    let unknown = TelegramError::Unknown { status: Some(status.as_u16()) };
    let payload: Map<String, Value> = serde_json::from_slice(body).unwrap_or_default();
    if status == StatusCode::OK {
        let sound = payload.get("ok") == Some(&Value::Bool(true)) && !payload.contains_key("error_code");
        return payload.get("result").filter(|_| sound).cloned().ok_or(unknown);
    }
    // 只有 Telegram 自己的规范答复才算「明确拒收」，网关的错误页一律按结果不明处理。
    let code = i64::from(status.as_u16());
    let description = payload.get("description").and_then(Value::as_str).unwrap_or_default().to_lowercase();
    let genuine = status.is_client_error()
        && payload.get("ok") == Some(&Value::Bool(false))
        && payload.get("error_code") == Some(&code.into())
        && !payload.contains_key("result")
        && !description.trim().is_empty();
    if !genuine {
        return Err(unknown);
    }
    const PERMISSION: [&str; 12] = [
        "not enough rights",
        "chat not found",
        "bot is not a member",
        "chat_write_forbidden",
        "bot was kicked",
        "need administrator rights",
        "channel_private",
        "chat_admin_required",
        "bot is not an administrator",
        "have no rights to send",
        "forbidden: bot",
        "forbidden: user",
    ];
    const CONTENT: [&str; 4] =
        ["message is too long", "can't parse entities", "message text is empty", "entities too long"];
    let mentions = |markers: &[&str]| markers.iter().any(|marker| description.contains(marker));
    let reason = if matches!(code, 400 | 403) && mentions(&PERMISSION) {
        Reason::Permission
    } else if code == 403 {
        // 说不清缘由的 403 不能拿来停用频道。
        return Err(unknown);
    } else if code == 400 && method == "sendMessage" && mentions(&CONTENT) {
        Reason::Content
    } else {
        Reason::Other
    };
    let retry_after = payload
        .get("parameters")
        .and_then(|parameters| parameters["retry_after"].as_i64())
        .filter(|seconds| (1..=86_400).contains(seconds));
    Err(TelegramError::Rejected { code, reason, retry_after })
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn parse(status: u16, body: &str) -> Reply {
        interpret("sendMessage", StatusCode::from_u16(status).unwrap(), body.as_bytes())
    }

    #[test]
    fn 只有规范答复才算明确拒收() {
        assert_eq!(parse(200, r#"{"ok":true,"result":7}"#), Ok(7.into()));
        assert_eq!(
            parse(
                429,
                r#"{"ok":false,"error_code":429,"description":"Too Many","parameters":{"retry_after":9}}"#
            ),
            Err(TelegramError::Rejected { code: 429, reason: Reason::Other, retry_after: Some(9) })
        );
        for (status, body) in [
            (200, r#"{"ok":false}"#),
            (200, "<html>"),
            (502, r#"{"ok":false,"error_code":400,"description":"x"}"#),
            (400, "<html>"),
            (403, r#"{"ok":false,"error_code":403,"description":"blocked by gateway"}"#),
        ] {
            assert_eq!(parse(status, body), Err(TelegramError::Unknown { status: Some(status) }), "{body}");
        }
    }

    #[test]
    fn 认出权限问题() {
        let body = r#"{"ok":false,"error_code":403,"description":"Forbidden: bot was kicked from the channel chat"}"#;
        assert!(matches!(parse(403, body), Err(TelegramError::Rejected { reason: Reason::Permission, .. })));
    }

    /// 起一个只答一次的本机服务，返回收到的完整请求。
    async fn exchange(reply: &'static str, uploads: Vec<Upload>) -> (Reply, String) {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        crate::install_tls();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut api = BotApi::new(Secret::new("1:test")).unwrap();
        api.base = format!("http://{}", listener.local_addr().unwrap());
        let server = async {
            let (mut stream, _) = listener.accept().await.unwrap();
            let mut seen = Vec::new();
            let mut buffer = [0; 4096];
            loop {
                let count = stream.read(&mut buffer).await.unwrap();
                seen.extend_from_slice(&buffer[..count]);
                let text = String::from_utf8_lossy(&seen).into_owned();
                let done = text.split_once("\r\n\r\n").is_some_and(|(head, body)| {
                    let head = head.to_lowercase();
                    let length = head.split("content-length: ").nth(1).unwrap().lines().next().unwrap();
                    body.len() >= length.parse().unwrap()
                });
                if done || count == 0 {
                    stream.write_all(reply.as_bytes()).await.unwrap();
                    return text;
                }
            }
        };
        tokio::join!(api.call("sendPhoto", json!({"chat_id": -5, "caption": "你好"}), uploads), server)
    }

    #[tokio::test]
    async fn 附件按表单上传() {
        let path = std::env::temp_dir().join(format!("papervane-{}", crate::store::new_id()));
        std::fs::write(&path, "PHOTO-BYTES").unwrap();
        let file = Arc::new(File::open(&path).unwrap());
        let upload =
            Upload { field: "photo".into(), file, name: "a.jpg".into(), mime: "image/jpeg", size: 11 };
        let reply =
            "HTTP/1.1 200 OK\r\ncontent-length: 22\r\nconnection: close\r\n\r\n{\"ok\":true,\"result\":1}";
        // 连发两次，确认重试时会从文件开头重新读。
        for _ in 0..2 {
            let (result, request) = exchange(reply, vec![upload.clone()]).await;
            assert_eq!(result, Ok(1.into()));
            for part in [
                "POST /bot1:test/sendPhoto",
                "name=\"photo\"; filename=\"a.jpg\"",
                "PHOTO-BYTES",
                "你好",
                "-5",
            ] {
                assert!(request.contains(part), "缺少 {part}");
            }
        }
        std::fs::remove_file(path).unwrap();
    }

    #[tokio::test]
    async fn 断在答复途中算结果不明而连不上算没发出() {
        let cut = "HTTP/1.1 200 OK\r\ncontent-length: 500\r\nconnection: close\r\n\r\n{\"ok\":true";
        assert_eq!(exchange(cut, Vec::new()).await.0, Err(TelegramError::Unknown { status: Some(200) }));
        assert_eq!(exchange("", Vec::new()).await.0, Err(TelegramError::Unknown { status: None }));

        let free = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap().local_addr().unwrap();
        let mut api = BotApi::new(Secret::new("1:test")).unwrap();
        api.base = format!("http://{free}");
        assert_eq!(api.call("sendMessage", json!({}), Vec::new()).await, Err(TelegramError::NotSent));
    }
}
