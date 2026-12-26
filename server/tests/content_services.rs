//! 私聊授权、可选服务、频道发送及回执的离线联合验证。
use std::sync::{Arc, Mutex};

use anyhow::Result;
use papervane::{
    demo::World,
    telegram::{Reason, TelegramError},
    translation::{Translator, endpoint},
};
use serde_json::{Value, json};

fn sql(world: &World, sql: &str) -> Result<()> {
    world.store.write(|db| Ok(db.execute_batch(sql)?))
}

#[tokio::test]
async fn 仅获同意的普通原文交给本机翻译且失败仍保留原文() -> Result<()> {
    papervane::install_tls();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let url = endpoint(&format!("http://{}/translate", listener.local_addr()?))?;
    let seen = Arc::new(Mutex::new(Vec::new()));
    let record = seen.clone();
    let app = axum::Router::new().route(
        "/translate",
        axum::routing::post(move |body: String| {
            let record = record.clone();
            async move {
                let params: Value = serde_json::from_str(&body).unwrap();
                let answer = if params["q"] == "hello" { "你好" } else { "" };
                record.lock().unwrap().push(params);
                json!({"translatedText":answer}).to_string()
            }
        }),
    );
    let server = tokio::spawn(async move { axum::serve(listener, app).await });
    let mut world = World::new(true, false)?;
    world.worker = world.worker.with_content_services(Some(Translator::new(url)?), None);
    world.bot = world.bot.with_translation(true);
    world.set_up().await?;
    world.press("关键词").await?;
    world.press("正文模板").await?;
    world.say("【{author}】{text}").await?;
    world.press("确认保存").await?;
    world.press("开启普通翻译").await?;
    world.publish("未确认", 0);
    world.advance().await?;
    assert!(seen.lock().unwrap().is_empty());
    world.press("同意外发并开启").await?;
    world.publish("hello", 0);
    world.advance().await?;
    world.publish("failed", 0);
    world.advance().await?;
    world.publish("受限占位", 0);
    assert_eq!(world.collector.run_once().await?, 1);
    sql(&world, "UPDATE x_posts SET content_restricted = 1 WHERE text = '受限占位'")?;
    world.worker.run_due(1).await?;
    let calls = world.channel_calls();
    assert_eq!(calls.len(), 4);
    let shown = calls[1].text();
    assert!(shown.starts_with("【小猫日记】hello\n\n译文\n你好"));
    for required in ["北京时间", "在 X 查看原帖", "@demo_bot"] {
        assert!(shown.contains(required));
    }
    assert!(calls[2].text().starts_with("【小猫日记】failed"));
    assert!(!calls[2].text().contains("译文"));
    assert!(world.tasks()?.contains(&("sent".into(), Some("translation_unavailable".into()))));
    assert_eq!(
        *seen.lock().unwrap(),
        ["hello", "failed"].map(|text| json!({"q": text, "source":"auto","target":"zh","format":"text"}))
    );
    server.abort();
    Ok(())
}

#[tokio::test]
async fn 首段回执后遇到本频道限流不再发第二段() -> Result<()> {
    let world = World::new(true, false)?;
    world.set_up().await?;
    world.publish(&"长文".repeat(3000), 0);
    sql(&world, "CREATE TEMP TRIGGER hold AFTER UPDATE OF receipt_parts ON delivery_tasks
        WHEN NEW.status = 'processing' AND NEW.telegram_message_id IS NOT NULL
        BEGIN
          UPDATE telegram_channels SET publish_retry_at = '2099-01-01 00:00:00.000000' WHERE id = NEW.channel_id;
        END;")?;
    world.advance().await?;
    assert_eq!(world.channel_calls().len(), 1);
    assert_eq!(world.tasks()?[0].0, "uncertain");
    let parts: String = world
        .store
        .read(|db| Ok(db.query_row("SELECT receipt_parts FROM delivery_tasks", [], |r| r.get(0))?))?;
    assert_eq!(serde_json::from_str::<Vec<Value>>(&parts)?.len(), 1);
    sql(&world, "UPDATE telegram_channels SET publish_retry_at = NULL")?;
    world.advance().await?;
    assert_eq!(world.channel_calls().len(), 1);
    Ok(())
}

#[tokio::test]
async fn 附件被拒时并发限流先退还名额且仅在到期后补发() -> Result<()> {
    let world = World::new(false, true)?;
    world.set_up().await?;
    world.publish("这是一张图", 1);
    world.script([Some(TelegramError::Rejected { code: 400, reason: Reason::Other, retry_after: None })]);
    sql(
        &world,
        "CREATE TEMP TRIGGER hold AFTER INSERT ON forward_cooldowns
        BEGIN
          UPDATE telegram_channels SET publish_retry_at = '2099-01-01 00:00:00.000000';
        END;",
    )?;
    world.advance().await?;
    assert_eq!(world.channel_calls().len(), 1);
    assert_eq!(world.tasks()?, [("queued".into(), Some("telegram_429".into()))]);
    let occupied: i64 = world
        .store
        .read(|db| Ok(db.query_row("SELECT count(*) FROM forward_cooldowns", [], |r| r.get(0))?))?;
    assert_eq!(occupied, 0);
    sql(
        &world,
        "DROP TRIGGER hold; UPDATE telegram_channels SET publish_retry_at = NULL;
        UPDATE delivery_tasks SET next_attempt_at = NULL",
    )?;
    world.advance().await?;
    assert_eq!(world.channel_calls().len(), 2);
    assert_eq!(world.tasks()?, [("sent".into(), None)]);
    Ok(())
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
#[tokio::test]
async fn 截图回执与登录墙会得到不同结论且不能冒充成功() -> Result<()> {
    use papervane::delivery::capture::Capture;
    use std::os::unix::fs::PermissionsExt;
    struct Temp(std::path::PathBuf);
    impl Drop for Temp {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let dir = std::env::temp_dir().join(papervane::store::new_id());
    std::fs::create_dir(&dir)?;
    let _cleanup = Temp(dir.clone());
    let helper = dir.join("fixture");
    let prepare = |body: &str| -> Result<()> {
        std::fs::write(
            &helper,
            format!(
                "#!/bin/sh\nread -r url || exit 1\ncase \"$url\" in https://x.com/little_cat/status/*) ;; *) exit 1 ;; esac\n{body}\n"
            ),
        )?;
        std::fs::set_permissions(&helper, std::fs::Permissions::from_mode(0o700))?;
        Ok(())
    };
    let mut world = World::new(true, false)?;
    world.worker = world.worker.with_content_services(None, Some(Capture::new(helper.clone())));
    world.set_up().await?;
    for (i, behavior) in [
        "exit 10",
        "printf '\\377\\330\\377\\001\\377\\331'",
        "exit 1",
        "printf '\\377\\330\\377\\001\\377\\331'",
    ]
    .iter()
    .enumerate()
    {
        prepare(behavior)?;
        world.publish(&format!("缺失的卡片 {i}"), 0);
        assert_eq!(world.collector.run_once().await?, 1);
        sql(&world, "UPDATE x_posts SET capture_required = 1")?;
        if i == 3 {
            world.script([Some(TelegramError::Rejected {
                code: 400,
                reason: Reason::Other,
                retry_after: None,
            })]);
        }
        world.worker.run_due(1).await?;
    }
    let calls = world.channel_calls();
    assert_eq!(calls.len(), 2);
    assert!(calls.iter().all(|call| call.method == "sendPhoto" && call.uploads == 1));
    assert!(calls[0].text().contains("在 X 查看原帖"));
    assert_eq!(
        world.tasks()?,
        [
            ("skipped".into(), Some("capture_login_required".into())),
            ("sent".into(), Some("capture_sent".into())),
            ("skipped".into(), Some("capture_unavailable".into())),
            ("skipped".into(), Some("capture_rejected".into())),
        ]
    );
    // 前一张截图尚在清理。后续任务应让出队列，稍后仍能发出。
    prepare("sleep 1; printf '\\377\\330\\377\\001\\377\\331'")?;
    let capture = Capture::new(helper.clone());
    let mut busy = std::pin::pin!(capture.capture("https://x.com/little_cat/status/101"));
    std::future::poll_fn(|cx| {
        assert!(busy.as_mut().poll(cx).is_pending());
        std::task::Poll::Ready(())
    })
    .await;
    world.publish("排队等截图", 0);
    assert_eq!(world.collector.run_once().await?, 1);
    sql(&world, "UPDATE x_posts SET capture_required = 1")?;
    world.worker.run_due(1).await?;
    assert_eq!(world.tasks()?.last(), Some(&("queued".into(), Some("capture_busy".into()))));
    assert_eq!(world.channel_calls().len(), 2);
    assert!(busy.await.is_ok());
    prepare("printf '\\377\\330\\377\\001\\377\\331'")?;
    sql(&world, "UPDATE delivery_tasks SET next_attempt_at = NULL WHERE status = 'queued'")?;
    world.worker.run_due(2).await?;
    world.worker.run_due(2).await?;
    assert_eq!(world.tasks()?.last(), Some(&("sent".into(), Some("capture_sent".into()))));
    assert_eq!(world.channel_calls().len(), 3);
    Ok(())
}
