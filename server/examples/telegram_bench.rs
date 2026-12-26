//! 专用模拟入口。只运行私聊菜单，数据全部在内存中，不加载服务配置，不访问 X。
use std::{env, net::SocketAddr, sync::Arc, time::Duration};

use anyhow::{Context, Result, ensure};
use papervane::{
    Fut,
    bot::{self, Bot},
    config::{JoinGate, Secret},
    demo::FakeSource,
    store::Store,
    telegram::{BotApi, Reply, Telegram, Upload},
};
use serde_json::{Value, json};

const CHANNEL: i64 = -10000000001;
const GROUP: i64 = -10000000002;

/// 通用测试台不维护这两个虚构会话的成员。只为它们提供合成会员资料，
/// 仍经正式首次准入流程，其他请求由测试台本机 API 接收。
struct BenchApi(BotApi);

impl Telegram for BenchApi {
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
        if method == "getUpdates" {
            return Box::pin(async move {
                // 模拟接口可能立即返回空批次，避免在回环上空转。
                tokio::time::sleep(Duration::from_millis(25)).await;
                self.0.call(method, params, uploads).await
            });
        }
        if method == "getChatMember"
            && matches!(params["chat_id"].as_i64(), Some(CHANNEL | GROUP))
            && let Some(id) = params["user_id"].as_i64().filter(|id| *id > 0)
        {
            return Box::pin(async move { Ok(json!({"status":"member","user":{"id":id}})) });
        }
        self.0.call(method, params, uploads)
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    papervane::install_tls();
    let root = env::var("BENCH_ROOT")?;
    let addr: SocketAddr =
        root.trim_end_matches('/').strip_prefix("http://").context("需要本机模拟 API")?.parse()?;
    let token = env::var("BENCH_TOKEN")?;
    ensure!(!token.is_empty() && !token.contains(['/', '?', '#']), "测试台令牌格式不正确");
    let api = Arc::new(BenchApi(BotApi::loopback(Secret::new(token), addr)?));
    let identity = bot::identify(api.as_ref()).await.map_err(|_| anyhow::anyhow!("模拟机器人无法识别"))?;
    let gate = JoinGate { channel_id: CHANNEL, group_id: GROUP, channel_url: None, group_url: None };
    let bot =
        Bot::new(Arc::new(Store::in_memory()?), api, Arc::new(FakeSource::default()), identity, Some(gate));
    papervane::app::bot_loop(&bot).await;
    Ok(())
}
