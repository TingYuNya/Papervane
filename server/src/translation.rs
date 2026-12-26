//! 可选的常规机器翻译。只给本机服务发送已获授权的公开原文，不传模板、账号和频道信息。
use std::time::Duration;

use anyhow::{Context, Result, ensure};
use reqwest::{Client, Url, redirect::Policy};
use serde_json::{Value, json};

const BAD_URL: &str = "PAPERVANE_TRANSLATE_URL 请填写本机翻译接口，例如 http://127.0.0.1:5000/translate";
const MAX_BYTES: usize = 96 * 1024;

pub fn endpoint(raw: &str) -> Result<Url> {
    let url = Url::parse(raw).context(BAD_URL)?;
    ensure!(
        url.scheme() == "http"
            && matches!(url.host_str(), Some("127.0.0.1" | "[::1]"))
            && url.port().is_some_and(|p| p != 0)
            && url.path() == "/translate"
            && url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none(),
        BAD_URL
    );
    Ok(url)
}

pub struct Translator {
    url: Url,
    client: Client,
}

impl Translator {
    pub fn new(url: Url) -> Result<Self> {
        let url = endpoint(url.as_str())?;
        let client = Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .connect_timeout(Duration::from_secs(1))
            .timeout(Duration::from_secs(6))
            .build()?;
        Ok(Self { url, client })
    }

    /// 结果不完整时返回空。禁止截断后冒充全文，也不因翻译失败阻塞原帖。
    pub(crate) async fn translate(&self, text: &str) -> Option<String> {
        if text.trim().is_empty() || text.chars().count() > 5000 {
            return None;
        }
        let body = json!({"source":"auto","target":"zh","format":"text","q":text});
        let mut response = self
            .client
            .post(self.url.clone())
            .header(reqwest::header::CONTENT_TYPE, "application/json")
            .body(body.to_string())
            .send()
            .await
            .ok()?;
        if !response.status().is_success() || response.content_length().is_some_and(|n| n > MAX_BYTES as u64)
        {
            return None;
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.ok()? {
            if bytes.len() + chunk.len() > MAX_BYTES {
                return None;
            }
            bytes.extend_from_slice(&chunk);
        }
        let data: Value = serde_json::from_slice(&bytes).ok()?;
        let result = data["translatedText"].as_str()?.trim();
        if result.is_empty()
            || result.chars().count() > 10_000
            || result.chars().any(|c| {
                (c.is_control() && !c.is_whitespace())
                    || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}')
            })
        {
            return None;
        }
        Some(result.to_owned())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 翻译服务只接受指定的本机地址() {
        for url in ["http://127.0.0.1:5000/translate", "http://[::1]:5000/translate"] {
            assert!(endpoint(url).is_ok());
        }
        for url in [
            "https://example.org/translate",
            "http://localhost:5000/translate",
            "http://127.0.0.1:5000/translate#x",
            "http://127.0.0.1:5000/translate?token=x",
            "http://x@127.0.0.1:5000/translate",
            "http://127.0.0.1:5000/admin",
            "http://127.0.0.1:0/translate",
        ] {
            assert!(endpoint(url).is_err());
        }
    }

    #[tokio::test]
    async fn 不跟随重定向不信任异常翻译() {
        crate::install_tls();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let translator = Translator::new(endpoint(&format!("http://{addr}/translate")).unwrap()).unwrap();
        let server = tokio::spawn(async move {
            let app = axum::Router::new()
                .route(
                    "/translate",
                    axum::routing::post(move |body: String| async move {
                        use axum::response::IntoResponse;
                        let value: Value = serde_json::from_str(&body).unwrap();
                        assert_eq!(value.as_object().unwrap().len(), 4);
                        match value["q"].as_str().unwrap() {
                            "redirect" => axum::response::Redirect::temporary("/forbidden").into_response(),
                            "oversize" => "x".repeat(MAX_BYTES + 1).into_response(),
                            "corrupt" => r#"{"translatedText":false}"#.into_response(),
                            _ => r#"{"translatedText":"你好"}"#.into_response(),
                        }
                    }),
                )
                .route("/forbidden", axum::routing::post(|| async { r#"{"translatedText":"unexpected"}"# }));
            axum::serve(listener, app).await.unwrap();
        });
        for text in ["redirect", "oversize", "corrupt", &"a".repeat(5001)] {
            assert_eq!(translator.translate(text).await, None);
        }
        assert_eq!(translator.translate("hello").await.as_deref(), Some("你好"));
        server.abort();
    }
}
