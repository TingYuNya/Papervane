//! 受限的网页读取：限时、限大小，不跟随跳转。

use std::time::Duration;

use reqwest::{Client, StatusCode, header, redirect::Policy};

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

pub async fn get(client: &Client, url: &str) -> Result<Vec<u8>, SourceError> {
    let network = |_| SourceError::Network;
    let mut response =
        client.get(url).header(header::ACCEPT, "application/json").send().await.map_err(network)?;
    match response.status() {
        StatusCode::OK => {}
        StatusCode::NOT_FOUND => return Err(SourceError::NotFound),
        StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN => return Err(SourceError::Denied),
        StatusCode::TOO_MANY_REQUESTS => return Err(SourceError::RateLimited(retry_after(&response))),
        _ => return Err(SourceError::Network),
    }
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(network)? {
        if body.len() + chunk.len() > MAX_BYTES {
            return Err(SourceError::Invalid);
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}

fn retry_after(response: &reqwest::Response) -> Option<i64> {
    let raw = response.headers().get(header::RETRY_AFTER)?.to_str().ok()?;
    let seconds = match raw.trim().parse::<i64>() {
        Ok(seconds) => seconds,
        Err(_) => (clock::parse_foreign(raw)? - clock::now()).num_seconds(),
    };
    (1..=86_400).contains(&seconds).then_some(seconds)
}
