//! 受限的网页读取：限时、限大小，不跟随跳转。

use std::time::Duration;

use reqwest::{Client, RequestBuilder, StatusCode, header, redirect::Policy};

use super::SourceError;
use crate::clock;

const MAX_BYTES: usize = 8 * 1024 * 1024;

pub fn client() -> reqwest::Result<Client> {
    Client::builder()
        .user_agent(concat!("Papervane/", env!("CARGO_PKG_VERSION")))
        .connect_timeout(Duration::from_secs(8))
        .timeout(Duration::from_secs(20))
        .redirect(Policy::none())
        .pool_max_idle_per_host(1)
        .pool_idle_timeout(Duration::from_secs(20))
        .build()
}

pub struct Answer {
    pub status: StatusCode,
    /// 对方要求等待的秒数。
    pub retry_after: Option<i64>,
    pub body: Vec<u8>,
}

/// 状态码的含义各家不同，由调用方判断。出错时不记录原文，网址里可能有密钥。
pub async fn fetch(request: RequestBuilder) -> Result<Answer, SourceError> {
    let network = |_| SourceError::Network;
    let mut response = request.send().await.map_err(network)?;
    let (status, retry_after) = (response.status(), retry_after(&response));
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(network)? {
        if body.len() + chunk.len() > MAX_BYTES {
            return Err(SourceError::Invalid);
        }
        body.extend_from_slice(&chunk);
    }
    Ok(Answer { status, retry_after, body })
}

fn retry_after(response: &reqwest::Response) -> Option<i64> {
    let header = |name: &str| response.headers().get(name)?.to_str().ok().map(str::trim);
    let wait = header(header::RETRY_AFTER.as_str()).and_then(|raw| match raw.parse::<i64>() {
        Ok(seconds) => Some(seconds),
        Err(_) => Some((clock::parse_foreign(raw)? - clock::now()).num_seconds()),
    });
    // X 官方接口用另一个字段给出解除限制的时刻。
    let reset = || Some(header("x-rate-limit-reset")?.parse::<i64>().ok()? - clock::now().timestamp());
    wait.or_else(reset).filter(|seconds| (1..=86_400).contains(seconds))
}
