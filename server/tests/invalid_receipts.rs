//! 用内存库模拟旧数据带来的异常回执。频道发送和私聊都走假接口。

use papervane::{
    delivery::Task,
    demo::{USER, World},
    manage::{self, Actor, Verdict},
    store::{user_by_telegram, workspaces},
};
use rusqlite::{ToSql, params};
use serde_json::json;

const OBJECT: &str = r#"{"message_ids":[101],"complete":true,"extra":"PRIVATE_MARKER"}"#;

async fn setup(status: &str, receipt: &dyn ToSql) -> (World, String) {
    let world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    world.publish("旧帖", 0);
    world.collector.run_once().await.unwrap();
    let id = world
        .store
        .write(|db| {
            db.execute(
                "UPDATE delivery_tasks SET status = ?1, receipt_parts = ?2",
                params![status, receipt],
            )?;
            Ok(db.query_row("SELECT id FROM delivery_tasks", [], |row| row.get(0))?)
        })
        .unwrap();
    (world, id)
}

#[tokio::test]
async fn 异常回执不自动重发且不阻塞新帖() {
    let (world, id) = setup("queued", &OBJECT).await;
    world.publish("正常新帖", 0);
    world.advance().await.unwrap();
    world.worker.recover().unwrap();
    world.worker.attempt(&id).await;
    let calls = world.channel_calls();
    assert_eq!(calls.len(), 1);
    assert!(calls[0].text().starts_with("正常新帖"));
    world
        .store
        .read(|db| {
            let task = Task::load(db, &id)?.unwrap();
            assert_eq!(task.status, "uncertain");
            assert_eq!(task.attempt, 0);
            let raw: String =
                db.query_row("SELECT receipt_parts FROM delivery_tasks WHERE id = ?1", [&id], |r| r.get(0))?;
            assert_eq!(raw, OBJECT);
            Ok(())
        })
        .unwrap();
}

#[tokio::test]
async fn 异常回执不能由管理员重试也不展示原文() {
    for status in ["uncertain", "failed"] {
        let (world, id) = setup(status, &OBJECT).await;
        let retry = world.store.write(|db| {
            let user = user_by_telegram(db, USER)?.unwrap();
            let space = &workspaces(db, &user)?[0];
            let actor = Actor { user: &user, space: &space.id, role: space.role };
            manage::review(db, actor, &id, None, Verdict::Retry)
        });
        assert!(retry.unwrap_err().to_string().contains("禁止重试"));
        assert_eq!(world.tasks().unwrap()[0].0, status);
        world.say("/records").await.unwrap();
        world.press("1 ·").await.unwrap();
        let (_, text, buttons) = world.screen().unwrap();
        assert!(text.contains("回执记录异常"));
        assert!(!text.contains("PRIVATE_MARKER"));
        assert!(!buttons.iter().any(|(name, _)| name.contains("重试")));
        if status == "uncertain" {
            world.press("已完整收到").await.unwrap();
            world.press("确认已收到").await.unwrap();
            world.advance().await.unwrap();
            assert_eq!(world.tasks().unwrap()[0].0, "sent");
            assert!(world.channel_calls().is_empty());
        }
    }
}

#[tokio::test]
async fn 正常空回执仍能首次发送() {
    for value in [None, Some("null"), Some("[]"), Some("  [ ]\n")] {
        let (world, _) = setup("queued", &value).await;
        world.advance().await.unwrap();
        assert_eq!(world.channel_calls().len(), 1);
        assert_eq!(world.tasks().unwrap()[0].0, "sent");
    }
}

#[tokio::test]
async fn 损坏的文本与非文本回执都转为待核对() {
    let blob = vec![0xff_u8, 0x00];
    for raw in [&"[" as &dyn ToSql, &"", &"false", &123, &blob] {
        let (world, id) = setup("queued", raw).await;
        world.worker.run_due(1).await.unwrap();
        assert!(world.channel_calls().is_empty());
        assert_eq!(world.tasks().unwrap()[0].0, "uncertain");
        let task = world.store.read(|db| Task::load(db, &id)).unwrap().unwrap();
        assert!(task.invalid_receipts && task.has_evidence());
        assert!(task.receipts.is_empty());
    }
}

#[tokio::test]
async fn 混合回执仅展示可核实的字段与分段() {
    let known = json!({"method": "sendMessage", "expected": 1, "message_ids": [77], "complete": true});
    let partial =
        json!({"method": "sendMediaGroup", "expected": 2, "message_ids": [null, 78], "complete": false});
    let (world, id) = setup("uncertain", &json!([known, partial]).to_string()).await;
    let task = world.store.read(|db| Task::load(db, &id)).unwrap().unwrap();
    assert!(!task.invalid_receipts && task.has_evidence());
    assert_eq!(task.receipts, [known.clone(), partial.clone()]);

    let mut extra = known.clone();
    extra["extra"] = json!("PRIVATE_MARKER");
    let malformed = json!([extra, partial, known, {"complete": true}, "PRIVATE_MARKER"]);
    let (world, id) = setup("uncertain", &malformed.to_string()).await;
    let task = world.store.read(|db| Task::load(db, &id)).unwrap().unwrap();
    assert!(task.invalid_receipts);
    assert_eq!(task.receipts, [known, partial]);
    world.say("/records").await.unwrap();
    world.press("1 ·").await.unwrap();
    let (_, text, _) = world.screen().unwrap();
    assert!(text.contains("频道已收到 1 段"));
    assert!(!text.contains("PRIVATE_MARKER"));
}
