//! Telegram 发送底部键盘失败时，主菜单仍要能恢复，不重做发帖或授权。
use anyhow::Result;
use papervane::{
    Fut,
    bot::{Bot, Identity},
    demo::{FakeTelegram, USER, World},
    telegram::{Reason, Reply, Telegram, TelegramError, Upload},
};
use serde_json::Value;
use std::{
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::time::Instant;

struct Fault {
    api: Arc<FakeTelegram>,
    error: TelegramError,
    sent: Mutex<Vec<Instant>>,
}

impl Telegram for Fault {
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
        Box::pin(async move {
            if method == "sendMessage" && params["chat_id"] == USER {
                let mut sent = self.sent.lock().unwrap();
                sent.push(Instant::now());
                if sent.len() <= 2 {
                    return Err(self.error);
                }
            }
            self.api.call(method, params, uploads).await
        })
    }
}

fn prepared(error: TelegramError) -> Result<(World, Arc<Fault>)> {
    let mut world = World::new(true, false)?;
    let api = Arc::new(Fault { api: world.telegram.clone(), error, sent: Mutex::default() });
    let identity = Identity { id: 99999, username: "demo_bot".into() };
    world.bot = Bot::new(world.store.clone(), api.clone(), world.source(), identity, None);
    Ok((world, api))
}

fn limited(seconds: i64) -> TelegramError {
    TelegramError::Rejected { code: 429, reason: Reason::Other, retry_after: Some(seconds) }
}

#[tokio::test(start_paused = true)]
async fn 连续两次异常后重新打开首页仍能操作() -> Result<()> {
    for error in [
        TelegramError::NotSent,
        TelegramError::Unknown { status: None },
        TelegramError::Unknown { status: Some(500) },
        limited(1),
    ] {
        let (world, api) = prepared(error)?;
        let _ = world.say("/start").await;
        tokio::time::advance(Duration::from_secs(4)).await;
        world.say("/start").await?;
        assert!(world.last_reply().contains("Papervane"));
        world.press("设置").await?;
        let (_, title, buttons) = world.screen().unwrap();
        assert!(title.contains("设置") && buttons.iter().any(|(name, _)| name.contains("管理员私钥")));
        if matches!(error, TelegramError::Rejected { .. }) {
            let times = api.sent.lock().unwrap();
            assert!(times[1] - times[0] >= Duration::from_secs(1));
            assert!(times[2] - times[1] >= Duration::from_secs(1));
        }
        assert!(world.channel_calls().is_empty());
    }
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 长限流不占住私聊循环也不提前再请求() -> Result<()> {
    let (world, api) = prepared(limited(30))?;
    let start = Instant::now();
    let _ = world.say("/start").await;
    let _ = world.say("/start").await;
    assert!(start.elapsed() < Duration::from_secs(3));
    assert_eq!(api.sent.lock().unwrap().len(), 1);
    tokio::time::advance(Duration::from_secs(31)).await;
    let _ = world.say("/start").await;
    assert_eq!(api.sent.lock().unwrap().len(), 2);
    tokio::time::advance(Duration::from_secs(31)).await;
    world.say("/start").await?;
    assert!(world.last_reply().contains("Papervane"));
    Ok(())
}
