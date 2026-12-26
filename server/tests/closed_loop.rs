//! 闭环测试：从私聊建规则，到帖子进频道，再到各种出错情形。全部离线。

use std::time::Duration;

use papervane::{
    app,
    demo::{USER, World},
    source::SourceError,
    telegram::{Reason, TelegramError},
};

const LOST: TelegramError = TelegramError::Unknown { status: None };

fn rejected(code: i64, reason: Reason, retry_after: Option<i64>) -> Option<TelegramError> {
    Some(TelegramError::Rejected { code, reason, retry_after })
}

async fn ready() -> World {
    let world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    world
}

fn states(world: &World) -> Vec<String> {
    world.tasks().unwrap().into_iter().map(|(status, _)| status).collect()
}

fn run(world: &World, sql: &str) {
    world.store.write(|db| Ok(db.execute_batch(sql)?)).unwrap();
}

fn text(world: &World, sql: &str) -> Option<String> {
    world.store.read(|db| Ok(db.query_row(sql, [], |row| row.get(0))?)).unwrap()
}

#[tokio::test]
async fn 建好规则后新帖只发一次() {
    let world = ready().await;
    assert!(world.last_reply().contains("已开始转发"));
    world.publish("第一条", 2);
    world.advance().await.unwrap();
    world.advance().await.unwrap();
    let calls = world.channel_calls();
    assert_eq!(calls.len(), 1);
    assert_eq!((calls[0].method.as_str(), calls[0].uploads), ("sendMediaGroup", 2));
    assert!(calls[0].text().starts_with("第一条\n\n— 小猫日记 · X / little_cat"));
    assert_eq!(states(&world), ["sent"]);
}

#[tokio::test]
async fn 规则启用前的帖子不转发() {
    let world = World::new(true, false).unwrap();
    world.publish("旧帖", 0);
    tokio::time::sleep(std::time::Duration::from_millis(1100)).await;
    world.set_up().await.unwrap();
    world.advance().await.unwrap();
    assert!(world.tasks().unwrap().is_empty());
}

#[tokio::test]
async fn 结果不明绝不重发可人工核对() {
    let world = ready().await;
    world.publish("不明", 0);
    world.script([Some(LOST)]);
    for _ in 0..3 {
        world.advance().await.unwrap();
    }
    assert_eq!(world.channel_calls().len(), 1);
    assert_eq!(states(&world), ["uncertain"]);

    // 人工确认没收到，才会再发。
    world.say("/records").await.unwrap();
    world.press("1 · 待核对").await.unwrap();
    world.press("没收到，重试").await.unwrap();
    assert_eq!(states(&world), ["uncertain"]);
    world.press("确认没收到").await.unwrap();
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 2);
    assert_eq!(states(&world), ["sent"]);
}

#[tokio::test]
async fn 长文发到一半中断后不能重试() {
    let world = ready().await;
    world.publish(&"长".repeat(5000), 0);
    world.script([None, Some(LOST)]);
    world.advance().await.unwrap();
    assert_eq!(states(&world), ["uncertain"]);
    world.say("/records").await.unwrap();
    world.press("1 · 待核对").await.unwrap();
    let (_, screen, buttons) = world.screen().unwrap();
    assert!(screen.contains("频道已收到 1 段"));
    assert!(!buttons.iter().any(|(name, _)| name.contains("重试")));
    world.press("已完整收到").await.unwrap();
    world.press("确认已收到").await.unwrap();
    assert_eq!(states(&world), ["sent"]);
}

#[tokio::test]
async fn 确定没发出的会等一等再试() {
    let world = ready().await;
    world.publish("断网", 0);
    world.script([Some(TelegramError::NotSent)]);
    world.advance().await.unwrap();
    assert_eq!(world.tasks().unwrap(), [("queued".into(), Some("telegram_unreachable".into()))]);
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 1, "没到时间不该再试");
    run(&world, "UPDATE delivery_tasks SET next_attempt_at = NULL");
    world.advance().await.unwrap();
    assert_eq!(states(&world), ["sent"]);
}

#[tokio::test]
async fn 限流时整个频道一起等() {
    let world = ready().await;
    world.publish("一", 0);
    world.publish("二", 0);
    world.script([rejected(429, Reason::Other, Some(120))]);
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 1);
    assert!(world.tasks().unwrap().iter().all(|t| *t == ("queued".into(), Some("telegram_429".into()))));
}

#[tokio::test]
async fn 失去频道权限会停规则并通知() {
    let world = ready().await;
    world.publish("一", 0);
    world.publish("二", 0);
    world.script([rejected(403, Reason::Permission, None)]);
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 1);
    assert_eq!(states(&world), ["failed", "skipped"]);
    assert!(world.last_reply().contains("发布权限已丢失"));
    assert_eq!(text(&world, "SELECT status FROM subscriptions").as_deref(), Some("paused"));
    assert_eq!(text(&world, "SELECT status FROM telegram_channels").as_deref(), Some("permission_lost"));
}

#[tokio::test]
async fn 附件被拒改发文字() {
    let world = ready().await;
    world.publish("图被拒", 1);
    world.script([rejected(400, Reason::Other, None)]);
    world.advance().await.unwrap();
    let methods: Vec<_> = world.channel_calls().into_iter().map(|call| call.method).collect();
    assert_eq!(methods, ["sendPhoto", "sendMessage"]);
    assert_eq!(world.tasks().unwrap(), [("sent".into(), Some("telegram_media_fallback".into()))]);
}

#[tokio::test]
async fn 普通用户五分钟一帖() {
    let world = World::new(false, true).unwrap();
    world.set_up().await.unwrap();
    world.publish("一", 0);
    world.publish("二", 0);
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 1);
    assert_eq!(world.tasks().unwrap()[1], ("queued".into(), Some("forward_cooldown".into())));
    let wait = "SELECT CAST((julianday(next_attempt_at) - julianday('now')) * 86400 AS INTEGER) || ''
                FROM delivery_tasks WHERE status = 'queued'";
    let seconds: i64 = text(&world, wait).unwrap().parse().unwrap();
    assert!((290..=300).contains(&seconds), "{seconds}");
    run(&world, "DELETE FROM forward_cooldowns; UPDATE delivery_tasks SET next_attempt_at = NULL");
    world.advance().await.unwrap();
    assert_eq!(states(&world), ["sent", "sent"]);
}

#[tokio::test]
async fn 没发出去会归还名额() {
    let world = World::new(false, true).unwrap();
    world.set_up().await.unwrap();
    world.publish("一", 0);
    world.publish("二", 0);
    world.script([rejected(400, Reason::Content, None)]);
    world.advance().await.unwrap();
    world.advance().await.unwrap();
    assert_eq!(states(&world), ["failed", "sent"]);
}

#[tokio::test]
async fn 重启后处理中的任务转为待核对() {
    let world = ready().await;
    world.publish("一", 0);
    world.collector.run_once().await.unwrap();
    run(&world, "UPDATE delivery_tasks SET status = 'processing', attempt_count = 1");
    assert_eq!(world.worker.recover().unwrap(), 1);
    world.advance().await.unwrap();
    assert_eq!(states(&world), ["uncertain"]);
    assert!(world.channel_calls().is_empty());
}

#[tokio::test]
async fn 暂停和删除规则后排队的不再发() {
    let world = ready().await;
    world.publish("一", 0);
    world.collector.run_once().await.unwrap();
    world.say("/rules").await.unwrap();
    world.press("little_cat").await.unwrap();
    world.press("删除").await.unwrap();
    world.press("确认删除").await.unwrap();
    world.advance().await.unwrap();
    assert!(world.channel_calls().is_empty());
    assert_eq!(world.tasks().unwrap(), [("skipped".into(), Some("subscription_not_active".into()))]);
}

#[tokio::test]
async fn 来源出错时读取位置不前移恢复后补齐() {
    let world = ready().await;
    let position = "SELECT last_seen_post_id FROM workspace_x_sources";
    let first = world.publish("一", 0);
    world.advance().await.unwrap();
    assert_eq!(text(&world, position), Some(first.clone()));

    world.publish("二", 0);
    world.fail_source(Some(SourceError::Network), false);
    world.advance().await.unwrap();
    assert_eq!(text(&world, position), Some(first.clone()));
    let issue = "SELECT collection_issue FROM workspace_x_sources";
    assert_eq!(text(&world, issue).as_deref(), Some("source_unavailable"));

    // 来源说中间有缺口：能发的照发，但位置不动。
    world.fail_source(None, true);
    world.advance().await.unwrap();
    assert_eq!(text(&world, position), Some(first));
    assert_eq!(text(&world, issue).as_deref(), Some("history_gap"));

    world.fail_source(None, false);
    let last = world.publish("三", 0);
    world.advance().await.unwrap();
    assert_eq!(text(&world, position), Some(last));
    assert_eq!(text(&world, issue), None);
    assert_eq!(states(&world), ["sent", "sent", "sent"]);
}

#[tokio::test]
async fn 编辑后只转符合的内容() {
    let world = ready().await;
    world.say("/rules").await.unwrap();
    world.press("little_cat").await.unwrap();
    world.press("编辑").await.unwrap();
    world.press("须有照片").await.unwrap();
    world.press("下一步").await.unwrap();
    world.press("确认保存").await.unwrap();
    assert!(world.last_reply().contains("已保存") && world.last_reply().contains("须有照片"));
    world.publish("没图", 0);
    world.publish("有图", 1);
    world.advance().await.unwrap();
    assert_eq!(world.channel_calls().len(), 1);
}

#[tokio::test]
async fn 陌生人不能使用() {
    let world = World::new(false, false).unwrap();
    world.say("/start").await.unwrap();
    assert!(world.last_reply().contains("只供受邀成员"));
    assert!(world.screen().is_none());
    assert_eq!(text(&world, "SELECT count(*) || '' FROM telegram_users").as_deref(), Some("0"));
}

#[tokio::test]
async fn 用过和伪造的按钮都无效() {
    let world = ready().await;
    world.say("/rules").await.unwrap();
    world.press("little_cat").await.unwrap();
    world.press("暂停").await.unwrap();
    let (id, _, buttons) = world.screen().unwrap();
    let confirm = buttons.iter().find(|(name, _)| name == "确认暂停").unwrap().1.clone();
    world.press_raw(id, "forged").await.unwrap();
    world.press_raw(id + 1, &confirm).await.unwrap();
    assert_eq!(text(&world, "SELECT status FROM subscriptions").as_deref(), Some("active"));
    world.press_raw(id, &confirm).await.unwrap();
    assert_eq!(text(&world, "SELECT status FROM subscriptions").as_deref(), Some("paused"));
    world.press("恢复").await.unwrap();
    world.press("确认恢复").await.unwrap();
    world.press_raw(id, &confirm).await.unwrap();
    assert_eq!(text(&world, "SELECT status FROM subscriptions").as_deref(), Some("active"));
}

#[tokio::test]
async fn 误发的密钥会被删除() {
    let world = ready().await;
    world.say("我的令牌 123456:abcdefghijklmnopqrstuvwxyz012345").await.unwrap();
    assert_eq!(world.count("deleteMessage"), 1);
    assert!(world.last_reply().contains("操作已取消"));
}

#[tokio::test]
async fn 本人没有频道权限不能绑定() {
    let world = World::new(true, false).unwrap();
    world.set_publishers(&[99_999]);
    world.say("/connect").await.unwrap();
    world.share_channel().await.unwrap();
    assert!(world.last_reply().contains("先确认你是该频道"));
    assert_eq!(text(&world, "SELECT count(*) || '' FROM telegram_channels").as_deref(), Some("0"));
    // 失败后选择器作废，不能拿旧的再试。
    world.set_publishers(&[USER, 99_999]);
    world.share_channel().await.unwrap();
    assert!(world.last_reply().contains("已失效"));
}

#[tokio::test]
async fn 取消关注和解绑会停掉排队() {
    let world = ready().await;
    world.publish("一", 0);
    world.collector.run_once().await.unwrap();
    world.say("/sources").await.unwrap();
    world.press("little_cat").await.unwrap();
    world.press("取消关注").await.unwrap();
    world.press("确认取消关注").await.unwrap();
    assert_eq!(world.tasks().unwrap(), [("skipped".into(), Some("source_unfollowed".into()))]);
    world.say("/channels").await.unwrap();
    world.press("我的频道").await.unwrap();
    world.press("解除绑定").await.unwrap();
    world.press("确认解除").await.unwrap();
    assert_eq!(text(&world, "SELECT status FROM telegram_channels").as_deref(), Some("disabled"));
    world.advance().await.unwrap();
    assert!(world.channel_calls().is_empty());
}

#[tokio::test(start_paused = true)]
async fn 错连其他空间频道的旧规则不挤占三条有效线路() {
    let world = World::new(false, true).unwrap();
    world.set_up().await.unwrap();
    run(&world, "INSERT INTO workspaces (id, name, created_at, updated_at)
        SELECT 'elsewhere', '另一个空间', created_at, updated_at FROM workspaces LIMIT 1;
        INSERT INTO telegram_channels (id, workspace_id, telegram_chat_id, title, created_at, updated_at)
        SELECT 'other', 'elsewhere', -505, '其他频道', created_at, updated_at FROM telegram_channels;
        INSERT INTO subscriptions (id, workspace_id, channel_id, x_source_id, created_by_user_id, created_at, updated_at)
        SELECT 'legacy', workspace_id, 'other', x_source_id, created_by_user_id, created_at, updated_at
        FROM subscriptions");
    for name in ["cat_two", "cat_three"] {
        tokio::time::advance(std::time::Duration::from_secs(10)).await;
        world.say("𝕏 账号").await.unwrap();
        world.press("添加 X 账号").await.unwrap();
        world.say(name).await.unwrap();
        world.press("确认添加").await.unwrap();
        world.press("确认并开始转发").await.unwrap();
    }
    let valid = "SELECT count(*) || '' FROM subscriptions r JOIN telegram_channels c
        ON c.id = r.channel_id AND c.workspace_id = r.workspace_id";
    assert_eq!(text(&world, valid).as_deref(), Some("3"));
    assert!(world.store.read(papervane::rules::over_limit).unwrap().is_empty());
}

#[tokio::test(start_paused = true)]
async fn 普通用户最多三条线路() {
    let world = World::new(false, true).unwrap();
    world.set_up().await.unwrap();
    for name in ["cat_two", "cat_three", "cat_four"] {
        // 隔开操作，免得被防刷拦下。
        tokio::time::advance(std::time::Duration::from_secs(10)).await;
        world.say("/sources").await.unwrap();
        world.press("添加 X 账号").await.unwrap();
        world.say(name).await.unwrap();
        world.press("确认添加").await.unwrap();
        world.press("确认并开始转发").await.unwrap();
    }
    assert!(world.last_reply().contains("最多绑定 3 条线路"));
    let rules = "SELECT count(*) || '' FROM subscriptions";
    assert_eq!(text(&world, rules).as_deref(), Some("3"));

    // 换绑要隔 5 分钟：删一条可立即补一条，再换就得等。
    for (name, allowed) in [("cat_two", true), ("cat_three", false)] {
        tokio::time::advance(std::time::Duration::from_secs(10)).await;
        world.say("/rules").await.unwrap();
        world.press(name).await.unwrap();
        world.press("删除").await.unwrap();
        world.press("确认删除").await.unwrap();
        world.say("/sources").await.unwrap();
        world.press(name).await.unwrap();
        world.press("新建转发").await.unwrap();
        world.press("确认并开始转发").await.unwrap();
        assert_eq!(world.last_reply().contains("已开始转发"), allowed, "{}", world.last_reply());
    }
}

#[tokio::test]
async fn 三个循环一起运行且停机时发完手头这条() {
    let world = ready().await;
    world.publish("一", 0);
    world.publish("二", 0);
    world.slow_down(Duration::from_millis(400));
    let (stop, signal) = tokio::sync::watch::channel(false);
    let service = app::serve(
        &world.store,
        &world.collector,
        &world.worker,
        &world.bot,
        None,
        Duration::from_millis(50),
        signal,
    );
    let operator = async {
        // 第一条还在路上时要求停机。
        tokio::time::sleep(Duration::from_millis(200)).await;
        stop.send(true).unwrap();
    };
    let both = async { tokio::join!(service, operator) };
    tokio::time::timeout(Duration::from_secs(3), both).await.expect("停机超时");
    assert_eq!(states(&world), ["sent", "queued"]);
    assert_eq!(world.channel_calls().len(), 1);
    assert!(world.count("getUpdates") > 0);
}
