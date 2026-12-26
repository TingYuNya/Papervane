//! 通过私聊日志进入试发。只使用内存库、模拟 Telegram 和本机占位附件。

use std::{fs::File, sync::Arc, time::Duration};

use papervane::{
    Fut,
    bot::{Bot, Identity},
    delivery::{Kind, MediaError, MediaStore, Settings, Worker},
    demo::{USER, World},
    telegram::{Reason, TelegramError, Upload},
};

struct Media(Duration);

impl MediaStore for Media {
    fn prepare<'a>(&'a self, _: &'a str, _: Kind) -> Fut<'a, Result<Upload, MediaError>> {
        Box::pin(async move {
            tokio::time::sleep(self.0).await;
            Ok(Upload {
                field: String::new(),
                file: Arc::new(File::open(std::env::current_exe().unwrap()).unwrap()),
                name: "sample.jpg".into(),
                mime: "image/jpeg",
                size: 1,
            })
        })
    }
}

fn connect(world: &mut World, timeout: Duration, media: Duration) -> Arc<Worker> {
    let settings =
        Settings { bot_username: "demo_bot".into(), max_attempts: 3, retry_base_seconds: 5, timeout };
    let worker =
        Arc::new(Worker::new(world.store.clone(), world.telegram.clone(), Arc::new(Media(media)), settings));
    let identity = Identity { id: 99_999, username: "demo_bot".into() };
    world.bot = Bot::new(world.store.clone(), world.telegram.clone(), world.source(), identity, None)
        .with_trial_worker(worker.clone());
    worker
}

async fn seeded(text: &str, images: usize) -> World {
    let mut world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    world.publish(text, images);
    world.advance().await.unwrap();
    connect(&mut world, Duration::from_secs(5), Duration::ZERO);
    world
}

fn run(world: &World, sql: &str) {
    world.store.write(|db| Ok(db.execute_batch(sql)?)).unwrap();
}

fn field(world: &World, sql: &str) -> String {
    world.store.read(|db| Ok(db.query_row(sql, [], |r| r.get(0))?)).unwrap()
}

fn state(world: &World) -> String {
    field(world, "SELECT status FROM test_deliveries ORDER BY created_at DESC LIMIT 1")
}

async fn select(world: &World) {
    world.say("/records").await.unwrap();
    world.press("· 成功").await.unwrap();
    world.press("预览试发").await.unwrap();
    world.press("我的频道").await.unwrap();
}

async fn confirm(world: &World) {
    select(world).await;
    world.press("核对试发频道").await.unwrap();
}

async fn send(world: &World) {
    world.press("确认向该频道真实发送").await.unwrap();
}

#[tokio::test(start_paused = true)]
async fn 正常停机等待已确认的后台试发写回回执() {
    let mut world = seeded("优雅停机", 1).await;
    let worker = connect(&mut world, Duration::from_secs(5), Duration::from_secs(2));
    confirm(&world).await;
    send(&world).await;
    assert_eq!(state(&world), "sending");
    let (_tx, stop) = tokio::sync::watch::channel(true);
    papervane::app::serve(
        &world.store,
        &world.collector,
        &worker,
        &world.bot,
        None,
        Duration::from_secs(60),
        stop,
    )
    .await;
    assert_eq!(state(&world), "sent");
    assert_eq!(world.channel_calls().len(), 2);
    assert_eq!(worker.recover().unwrap(), 0);
    assert_eq!(state(&world), "sent");
}

#[tokio::test]
async fn 双确认仅发送一次并保留原任务() {
    let world = seeded("历史样本", 2).await;
    let original = field(&world, "SELECT receipt_parts FROM delivery_tasks");
    select(&world).await;
    assert_eq!(state(&world), "prepared");
    assert!(world.last_reply().contains("历史样本"));
    assert!(!field(&world, "SELECT snapshot FROM test_deliveries").contains("历史样本"));
    world.press("核对试发频道").await.unwrap();
    assert!(world.last_reply().contains("再发布一次"));
    let (message, _, rows) = world.screen().unwrap();
    let (_, data) = rows.iter().find(|(name, _)| name.contains("真实发送")).unwrap();
    assert_eq!(world.channel_calls().len(), 1);
    world.press_raw(message, data).await.unwrap();
    world.press_raw(message, data).await.unwrap();
    assert_eq!(state(&world), "sent");
    assert_eq!(world.channel_calls().len(), 2);
    assert_eq!(world.channel_calls()[1].uploads, 2);
    assert_eq!(field(&world, "SELECT receipt_parts FROM delivery_tasks"), original);
    assert_ne!(field(&world, "SELECT receipt_parts FROM test_deliveries"), original);
    select(&world).await;
    assert!(world.last_reply().contains("避免重复"));
}

#[tokio::test]
async fn 首段回执落盘后断线不能声明一条未收() {
    let world = seeded(&"长".repeat(5000), 0).await;
    confirm(&world).await;
    world.script([None, Some(TelegramError::Unknown { status: None })]);
    send(&world).await;
    assert_eq!(state(&world), "uncertain");
    assert!(field(&world, "SELECT receipt_parts FROM test_deliveries").contains("message_ids"));
    assert!(!world.screen().unwrap().2.iter().any(|(s, _)| s.contains("没收到")));
    let count = world.channel_calls().len();
    world.press("已完整收到").await.unwrap();
    world.press("确认已完整收到").await.unwrap();
    assert_eq!(state(&world), "sent");
    world.worker.recover().unwrap();
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), count);
}

#[tokio::test]
async fn 重启只恢复为待核对且人工核对不重发() {
    let mut world = seeded("中断", 0).await;
    confirm(&world).await;
    run(&world, "UPDATE test_deliveries SET status = 'sending', started_at = created_at");
    world.worker.recover().unwrap();
    assert_eq!(state(&world), "uncertain");
    connect(&mut world, Duration::from_secs(5), Duration::ZERO);
    select(&world).await;
    assert!(world.last_reply().contains("避免重复"));
    world.say("/records").await.unwrap();
    world.press("我的试发记录").await.unwrap();
    world.press("待核对").await.unwrap();
    world.press("一条都没收到").await.unwrap();
    assert_eq!(state(&world), "uncertain");
    world.press("确认一条都没收到").await.unwrap();
    assert_eq!(state(&world), "failed");
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 1);
}

#[tokio::test]
async fn 试发限流后正式任务和其他预览都要等待() {
    let world = seeded("限流", 0).await;
    confirm(&world).await;
    world.script([Some(TelegramError::Rejected {
        code: 429,
        reason: Reason::Other,
        retry_after: Some(123),
    })]);
    send(&world).await;
    assert_eq!(state(&world), "failed");
    confirm(&world).await;
    send(&world).await;
    assert!(world.last_reply().contains("等待发送"));
    world.publish("后续正式任务", 0);
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 2);
    assert_eq!(world.tasks().unwrap()[1].1.as_deref(), Some("telegram_429"));
}

#[tokio::test]
async fn 试发不能绕过普通用户冷却也会占用正式名额() {
    let world = seeded("冷却", 0).await;
    run(&world, "UPDATE telegram_users SET is_platform_admin = 0;
        INSERT INTO forward_cooldowns SELECT 'user:' || id, 'other', '2099-01-01 00:00:00.000000' FROM telegram_users;");
    confirm(&world).await;
    send(&world).await;
    assert!(world.last_reply().contains("等待发送"));
    assert_eq!(world.channel_calls().len(), 1);
    run(&world, "DELETE FROM forward_cooldowns");
    confirm(&world).await;
    send(&world).await;
    assert_eq!(state(&world), "sent");
    world.publish("冷却期的新帖", 0);
    world.advance().await.unwrap();
    assert_eq!(world.tasks().unwrap()[1].1.as_deref(), Some("forward_cooldown"));
    assert_eq!(world.channel_calls().len(), 2);
}

#[tokio::test]
async fn 预览后变更内容目标授权和有效期均拦截() {
    for sql in [
        "UPDATE x_posts SET text = '另一段正文'",
        "UPDATE x_posts SET content_restricted = 1",
        "UPDATE telegram_channels SET telegram_chat_id = -100987",
        "UPDATE channel_authorizations SET verification_status = 'permission_lost'",
        "UPDATE test_deliveries SET expires_at = '2001-01-01 00:00:00.000000'",
        "UPDATE telegram_users SET is_platform_admin = 0; UPDATE workspace_members SET role = 'viewer'",
        "UPDATE delivery_tasks SET status = 'uncertain'",
    ] {
        let world = seeded("不应发送", 0).await;
        confirm(&world).await;
        run(&world, sql);
        send(&world).await;
        assert_eq!(world.channel_calls().len(), 1, "{sql}");
        assert_eq!(state(&world), "prepared", "{sql}");
    }
    let world = seeded("机器人失去权限", 0).await;
    confirm(&world).await;
    world.set_publishers(&[USER]);
    send(&world).await;
    assert_eq!(world.channel_calls().len(), 1);
    assert_eq!(state(&world), "prepared");
}

#[tokio::test]
async fn 第一段之后撤销权限则保留证据并停发() {
    let world = seeded(&"分".repeat(5000), 0).await;
    confirm(&world).await;
    let before = world.channel_calls().len();
    run(
        &world,
        "CREATE TRIGGER revoke AFTER UPDATE OF receipt_parts ON test_deliveries
        BEGIN UPDATE channel_authorizations SET verification_status = 'permission_lost'; END;",
    );
    send(&world).await;
    assert_eq!(world.channel_calls().len(), before + 1);
    assert_eq!(state(&world), "uncertain");
    assert!(world.last_reply().contains("已确认的消息编号"));
}

#[tokio::test(start_paused = true)]
async fn 附件超时确定未发送而发送中超时必须核对() {
    for preflight in [true, false] {
        let mut world = seeded("超时", 1).await;
        let delay = Duration::from_millis(100);
        let media = if preflight { delay } else { Duration::ZERO };
        connect(&mut world, Duration::from_millis(30), media);
        confirm(&world).await;
        if !preflight {
            // 单次操作 20ms，复查发起人通过，随后在真正的发送请求中超时。
            world.slow_down(Duration::from_millis(20));
        }
        send(&world).await;
        assert_eq!(state(&world), if preflight { "failed" } else { "uncertain" });
        world.worker.recover().unwrap();
        world.advance().await.unwrap();
        assert_eq!(world.channel_calls().len(), 1);
    }
}

#[tokio::test(start_paused = true)]
async fn 首段已送达而后续权限核验超时不能称未发送或重新试发() {
    let mut world = seeded(&"长".repeat(5000), 0).await;
    let worker = connect(&mut world, Duration::from_millis(50), Duration::ZERO);
    confirm(&world).await;
    let before = world.channel_calls().len();
    // 首次核验与首段发送各用 20ms，计时器在第二次核验时到期。
    world.slow_down(Duration::from_millis(20));
    send(&world).await;
    assert_eq!(world.channel_calls().len(), before + 1);
    assert_eq!(state(&world), "uncertain");
    assert_eq!(field(&world, "SELECT error_code FROM test_deliveries"), "delivery_timeout_uncertain");
    let first = field(
        &world,
        "SELECT CAST(telegram_message_id AS TEXT) FROM test_deliveries
        WHERE telegram_message_id > 0 AND json_array_length(receipt_parts) = 1
        AND json_extract(receipt_parts, '$[0].complete') = 1
        AND json_extract(receipt_parts, '$[0].message_ids[0]') = telegram_message_id",
    );
    let (_, text, buttons) = world.screen().unwrap();
    assert!(text.contains("待核对") && text.contains("超时") && text.contains(&first));
    assert!(!text.contains("没有发出") && !text.contains("未发出"));
    assert!(!buttons.iter().any(|(label, _)| label.contains("没收到") || label.contains("重新试发")));
    worker.recover().unwrap();
    world.advance().await.unwrap();
    select(&world).await;
    assert!(world.last_reply().contains("避免重复"));
    assert_eq!(world.channel_calls().len(), before + 1);
}

#[tokio::test]
async fn 旧试发结果与回执矛盾时只允许人工确认已收() {
    for (status, code) in [
        ("uncertain", "delivery_preflight_timeout"),
        ("failed", "trial_confirm_not_sent"),
        ("failed", "content_scope_unavailable"),
    ] {
        let world = seeded("旧试发", 0).await;
        select(&world).await;
        world
            .store
            .write(|db| {
                db.execute(
                    "UPDATE test_deliveries SET status = ?1, error_code = ?2,
                receipt_parts = '[{\"message_ids\":[null],\"complete\":false}]'",
                    [status, code],
                )?;
                Ok(())
            })
            .unwrap();
        world.say("/records").await.unwrap();
        world.press("我的试发记录").await.unwrap();
        world.press("待核对").await.unwrap();
        let (_, text, buttons) = world.screen().unwrap();
        assert!(!text.contains("没有发出") && !text.contains("未发出") && !text.contains("未发送"));
        assert!(!buttons.iter().any(|(name, _)| name.contains("没收到")));
        assert_eq!(state(&world), status, "查看记录不应修改原始数据");
        world.press("已完整收到").await.unwrap();
        world.press("确认已完整收到").await.unwrap();
        assert_eq!(state(&world), "sent");
        assert!(field(&world, "SELECT receipt_parts FROM test_deliveries").contains("message_ids"));
        assert_eq!(world.channel_calls().len(), 1);
    }
}

fn add_target(world: &World) {
    run(world, "INSERT INTO telegram_channels
        (id,workspace_id,telegram_chat_id,title,status,bot_can_post,created_at,updated_at)
        SELECT 'other',workspace_id,-100888,'频道乙','active',1,created_at,updated_at FROM telegram_channels;
        INSERT INTO channel_authorizations (id,channel_id,telegram_user_id,telegram_role,verified_at,last_checked_at)
        SELECT 'auth2','other',telegram_user_id,telegram_role,verified_at,last_checked_at FROM channel_authorizations;
        INSERT INTO subscriptions (id,workspace_id,channel_id,x_source_id,status,created_at,updated_at)
        SELECT 'rule2',workspace_id,'other',x_source_id,'active',created_at,updated_at FROM subscriptions;");
}

#[tokio::test]
async fn 跨频道试发和正式任务按目标和帖子双向防重() {
    let mut world = seeded("两个目标", 0).await;
    add_target(&world);
    run(&world, "INSERT INTO delivery_tasks (id,workspace_id,channel_id,post_id,subscription_id,content_verified,created_at,updated_at)
        SELECT 'target',workspace_id,'other',post_id,'rule2',1,created_at,updated_at FROM delivery_tasks;");
    for status in ["queued", "processing", "uncertain", "failed"] {
        connect(&mut world, Duration::from_secs(5), Duration::ZERO);
        run(&world, &format!("UPDATE delivery_tasks SET status = '{status}' WHERE id = 'target'"));
        world.say("/records").await.unwrap();
        world.press("· 成功").await.unwrap();
        world.press("预览试发").await.unwrap();
        world.press("频道乙").await.unwrap();
        if status != "failed" {
            assert!(world.last_reply().contains("正式转发日志"), "{status}");
            continue;
        }
        assert!(!world.last_reply().contains("再发布一次"));
        world.press("核对试发频道").await.unwrap();
        send(&world).await;
        assert_eq!(state(&world), "sent");
        assert_eq!(field(&world, "SELECT channel_id FROM test_deliveries"), "other");
        assert_eq!(world.channel_calls().len(), 1);
    }
    run(&world, "UPDATE delivery_tasks SET status = 'queued' WHERE id = 'target'");
    world.worker.run_due(1).await.unwrap();
    assert_eq!(field(&world, "SELECT status FROM delivery_tasks WHERE id = 'target'"), "skipped");
    assert_eq!(
        field(&world, "SELECT last_error_code FROM delivery_tasks WHERE id = 'target'"),
        "delivery_trial_pending"
    );
}

#[tokio::test]
async fn 管理员也不能使用或读取别人的预览() {
    let world = seeded("私人样本", 0).await;
    confirm(&world).await;
    run(
        &world,
        "INSERT INTO telegram_users (id,telegram_id,first_name,created_at,updated_at)
          SELECT 'second',321,'同事',created_at,updated_at FROM telegram_users;
          UPDATE test_deliveries SET created_by_user_id = 'second'",
    );
    send(&world).await;
    assert_eq!(world.channel_calls().len(), 1);
    assert!(world.last_reply().contains("找不到你的试发记录"));
    world.say("/records").await.unwrap();
    world.press("我的试发记录").await.unwrap();
    assert!(world.last_reply().contains("暂无记录"));
}

#[tokio::test(start_paused = true)]
async fn 慢下载期间仅撤销发起人的实时发布权限也不再发送() {
    let mut world = seeded("下载期间撤权", 1).await;
    connect(&mut world, Duration::from_secs(5), Duration::from_secs(1));
    confirm(&world).await;
    send(&world).await;
    assert_eq!(state(&world), "sending");
    let checks = world.count("getChatMember");
    // 模拟 Telegram 中撤销操作者权限。机器人的权限、库里的绑定记录均未变化。
    world.set_publishers(&[99_999]);
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert!(world.count("getChatMember") > checks);
    assert_eq!(state(&world), "failed");
    assert_eq!(field(&world, "SELECT error_code FROM test_deliveries"), "test_delivery_revoked");
    assert_eq!(world.channel_calls().len(), 1);
}

#[tokio::test(start_paused = true)]
async fn 慢下载期间样本内容变化则不发送旧预览或新版本() {
    let mut world = seeded("预览原文", 1).await;
    connect(&mut world, Duration::from_secs(5), Duration::from_secs(1));
    confirm(&world).await;
    send(&world).await;
    assert_eq!(state(&world), "sending");
    run(&world, "UPDATE x_posts SET text = '新版本正文'");
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert_eq!(state(&world), "failed");
    assert_eq!(field(&world, "SELECT error_code FROM test_deliveries"), "test_delivery_revoked");
    assert_eq!(world.channel_calls().len(), 1);
}

#[tokio::test]
async fn 旧试发失败无首编号仍按回执内容阻止正式重复发送() {
    for (receipt, blocked) in [
        (Some(r#"[{"method":"sendMessage","expected":1,"message_ids":[null],"complete":false}]"#), true),
        (Some("不可识别的旧记录"), true),
        (Some("[]"), false),
        (Some(" [ ] "), false),
        (Some("null"), false),
        (None, false),
    ] {
        let world = seeded("旧记录", 0).await;
        add_target(&world);
        // 历史样本位于频道乙，旧试发和新正式任务都指向原模拟频道。
        run(&world, "UPDATE delivery_tasks SET channel_id = 'other', subscription_id = 'rule2'");
        select(&world).await;
        world
            .store
            .write(|db| {
                db.execute(
                    "UPDATE test_deliveries SET status = 'failed', telegram_message_id = NULL,
                        receipt_parts = ?1",
                    [receipt],
                )?;
                Ok(())
            })
            .unwrap();
        queue_target(&world);
        world.worker.run_due(1).await.unwrap();
        let actual = field(&world, "SELECT status FROM delivery_tasks WHERE id = 'target'");
        assert_eq!(actual, if blocked { "skipped" } else { "sent" }, "{receipt:?}");
        assert_eq!(world.channel_calls().len(), if blocked { 1 } else { 2 });
    }
}

const QUEUE_TARGET: &str = "INSERT INTO delivery_tasks
        (id,workspace_id,channel_id,post_id,subscription_id,content_verified,created_at,updated_at)
        SELECT 'target',r.workspace_id,r.channel_id,t.post_id,r.id,1,t.created_at,t.updated_at
        FROM delivery_tasks t JOIN subscriptions r ON r.x_source_id =
        (SELECT x_source_id FROM x_posts WHERE id = t.post_id) WHERE r.channel_id != 'other'";

fn queue_target(world: &World) {
    run(world, QUEUE_TARGET);
}

#[tokio::test]
async fn 首段回执落库同时排入无发送痕迹的正式任务不会打断尾段() {
    for (status, receipts, complete) in [
        ("queued", "NULL", true),
        ("processing", "NULL", false),
        ("queued", "'[{\"message_ids\":[null],\"complete\":false}]'", false),
    ] {
        let world = seeded(&"长".repeat(5000), 0).await;
        add_target(&world);
        run(&world, "UPDATE delivery_tasks SET channel_id = 'other', subscription_id = 'rule2'");
        confirm(&world).await;
        let before = world.channel_calls().len();
        run(
            &world,
            &format!(
                "CREATE TRIGGER enqueue_after_first AFTER UPDATE OF receipt_parts ON test_deliveries
            WHEN OLD.receipt_parts IS NULL AND NEW.telegram_message_id > 0
            BEGIN {QUEUE_TARGET};
                UPDATE delivery_tasks SET status = '{status}', receipt_parts = {receipts} WHERE id = 'target';
            END;"
            ),
        );
        send(&world).await;
        assert_eq!(state(&world), if complete { "sent" } else { "uncertain" }, "{status} {receipts}");
        assert_eq!(world.channel_calls().len(), before + if complete { 2 } else { 1 });
        if complete {
            assert_eq!(
                field(
                    &world,
                    "SELECT CAST(json_array_length(receipt_parts) AS TEXT)
                FROM test_deliveries WHERE json_extract(receipt_parts, '$[1].complete') = 1"
                ),
                "2"
            );
            world.worker.run_due(1).await.unwrap();
            assert_eq!(field(&world, "SELECT status FROM delivery_tasks WHERE id = 'target'"), "skipped");
            assert_eq!(
                field(&world, "SELECT last_error_code FROM delivery_tasks WHERE id = 'target'"),
                "delivery_trial_pending"
            );
            assert_eq!(world.channel_calls().len(), before + 2);
        }
    }
}

#[tokio::test(start_paused = true)]
async fn 正式任务等试发结束且试发未发送时仅补发一次() {
    let mut world = seeded("预览原文", 1).await;
    add_target(&world);
    run(&world, "UPDATE delivery_tasks SET channel_id = 'other', subscription_id = 'rule2'");
    connect(&mut world, Duration::from_secs(5), Duration::from_secs(1));
    confirm(&world).await;
    send(&world).await;
    assert_eq!(state(&world), "sending");
    queue_target(&world);
    world.worker.run_due(1).await.unwrap();
    assert_eq!(field(&world, "SELECT status FROM delivery_tasks WHERE id = 'target'"), "queued");
    assert_eq!(
        field(
            &world,
            "SELECT CAST(next_attempt_at IS NOT NULL AND attempt_count = 0 AS TEXT)
        FROM delivery_tasks WHERE id = 'target'"
        ),
        "1"
    );
    assert_eq!(world.channel_calls().len(), 1);
    run(&world, "UPDATE x_posts SET text = '新版本正文'");
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert_eq!(state(&world), "failed");
    assert_eq!(field(&world, "SELECT error_code FROM test_deliveries"), "test_delivery_revoked");
    assert_eq!(world.channel_calls().len(), 1);
    // 数据库使用真实 UTC 时钟，手动令延期任务到期。
    run(&world, "UPDATE delivery_tasks SET next_attempt_at = NULL WHERE id = 'target'");
    world.worker.run_due(1).await.unwrap();
    world.worker.run_due(1).await.unwrap();
    assert_eq!(field(&world, "SELECT status FROM delivery_tasks WHERE id = 'target'"), "sent");
    let calls = world.channel_calls();
    assert_eq!(calls.len(), 2);
    assert!(calls[1].text().contains("新版本正文"));
}
