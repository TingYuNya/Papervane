//! 走私聊按钮、模拟采集与频道回执，核对每条规则单独生效。

use std::time::Duration;

use anyhow::Result;
use papervane::{
    demo::World,
    preferences::{Preferences, load},
};

async fn open() -> Result<World> {
    let world = World::new(true, false)?;
    world.set_up().await?;
    world.press("关键词").await?;
    Ok(world)
}

fn saved(world: &World) -> Result<Preferences> {
    world.store.read(|db| {
        let id: String = db.query_row("SELECT id FROM subscriptions", [], |row| row.get(0))?;
        load(db, &id)
    })
}

async fn edit(world: &World, label: &str, input: &str) -> Result<()> {
    world.press(label).await?;
    world.say(input).await?;
    world.press("确认保存").await?;
    assert!(world.last_reply().contains("已保存"));
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 从规则详情保存到投递仍保留正文与全部页脚() -> Result<()> {
    let world = open().await?;
    edit(&world, "包含关键词", "猫, DOG").await?;
    edit(&world, "排除关键词", "广告").await?;
    tokio::time::advance(Duration::from_secs(11)).await;
    world.press("正文模板").await?;
    world.say("【{author}】\n{text}\n完").await?;
    assert!(world.last_reply().contains("【小猫日记】\n这是一条示例正文\n完"));
    world.press("确认保存").await?;
    world.publish("小猫广告", 0);
    world.publish("一只鸟", 0);
    world.publish("A dog {author}", 1);
    world.advance().await?;
    let calls = world.channel_calls();
    assert_eq!(calls.len(), 1);
    let text = calls[0].text();
    assert!(text.starts_with("【小猫日记】\nA dog {author}\n完\n\n— 小猫日记"));
    for footer in ["北京时间", "在 X 查看原帖", "@demo_bot"] {
        assert!(text.contains(footer));
    }
    Ok(())
}

#[tokio::test]
async fn 非法模板可重输取消不落库() -> Result<()> {
    let world = open().await?;
    world.press("正文模板").await?;
    world.say("隐藏正文 {token}").await?;
    assert!(world.last_reply().contains("必须有一个 {text}"));
    world.say("标题\n{text}").await?;
    assert!(world.last_reply().contains("标题\n这是一条示例正文"));
    world.press("取消").await?;
    assert_eq!(saved(&world)?, Preferences::default());
    Ok(())
}

#[tokio::test]
async fn 旧确认不能覆盖清空后的设置() -> Result<()> {
    let world = open().await?;
    world.press("包含关键词").await?;
    world.say("限定词").await?;
    let (id, _, buttons) = world.screen().unwrap();
    let (_, data) = buttons.iter().find(|(label, _)| label.contains("确认保存")).unwrap();
    world.press_raw(id, data).await?;
    assert!(!saved(&world)?.matches("无关内容"));
    world.press("包含关键词").await?;
    world.press("清空").await?;
    world.press("确认保存").await?;
    let cleared = saved(&world)?;
    assert!(cleared.matches("无关内容"));
    world.press_raw(id, data).await?;
    assert_eq!(saved(&world)?, cleared);
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 过期输入和过期确认不会落库() -> Result<()> {
    let world = open().await?;
    world.press("排除关键词").await?;
    tokio::time::advance(Duration::from_secs(601)).await;
    world.say("过期文字").await?;
    assert!(world.last_reply().contains("请点菜单操作"));
    world.say("/rules").await?;
    world.press("little_cat").await?;
    world.press("关键词").await?;
    world.press("排除关键词").await?;
    world.say("要过滤的词").await?;
    tokio::time::advance(Duration::from_secs(601)).await;
    world.press("确认保存").await?;
    assert_eq!(saved(&world)?, Preferences::default());
    Ok(())
}

#[tokio::test]
async fn 另一位管理员已修改偏好时旧确认失效() -> Result<()> {
    let world = open().await?;
    world.press("包含关键词").await?;
    world.say("旧候选").await?;
    world.store.write(|db| {
        db.execute(
            "INSERT INTO rule_preferences (subscription_id, include_words) SELECT id, '新决定' FROM subscriptions",
            [],
        )?;
        Ok(())
    })?;
    world.press("确认保存").await?;
    assert!(world.last_reply().contains("已变化"));
    let prefs = saved(&world)?;
    assert!(prefs.matches("新决定"));
    assert!(!prefs.matches("旧候选"));
    Ok(())
}

#[tokio::test]
async fn 发帖权在确认前丢失不保存() -> Result<()> {
    let world = open().await?;
    world.press("正文模板").await?;
    world.say("新的前缀 {text}").await?;
    world.set_publishers(&[]);
    world.press("确认保存").await?;
    assert!(world.last_reply().contains("发布消息"));
    assert_eq!(saved(&world)?, Preferences::default());
    Ok(())
}

#[tokio::test]
async fn 旧规则保留原转发起点且删除时清理偏好() -> Result<()> {
    let world = open().await?;
    let original = world.store.write(|db| {
        Ok(db.query_row("UPDATE subscriptions SET activated_at = NULL RETURNING updated_at", [], |r| {
            r.get::<_, String>(0)
        })?)
    })?;
    edit(&world, "排除关键词", "测试").await?;
    let since = world.store.read(|db| {
        Ok(db.query_row("SELECT activated_at FROM subscriptions", [], |r| r.get::<_, String>(0))?)
    })?;
    assert_eq!(since, original);
    world.press("返回规则详情").await?;
    world.press("删除").await?;
    world.press("确认删除").await?;
    assert!(!world.store.read(|db| papervane::store::exists(db, "SELECT 1 FROM rule_preferences", []))?);
    Ok(())
}

#[tokio::test]
async fn 已排队的帖子再次按原文核对新关键词() -> Result<()> {
    let world = open().await?;
    world.publish("已排队", 0);
    world.collector.run_once().await?;
    assert_eq!(world.tasks()?, [("queued".into(), None)]);
    edit(&world, "排除关键词", "已排队").await?;
    world.worker.run_due(1).await?;
    assert!(world.channel_calls().is_empty());
    assert_eq!(world.tasks()?, [("skipped".into(), Some("delivery_rule_mismatch".into()))]);
    Ok(())
}
