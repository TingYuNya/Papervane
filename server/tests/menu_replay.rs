//! 本机合成的 Telegram 更新，覆盖首次准入、按钮重放、限流和恢复。
use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    time::Duration,
};

use anyhow::Result;
use papervane::{
    Fut,
    bot::{Bot, Identity},
    config::JoinGate,
    demo::{FakeSource, FakeTelegram, USER, World},
    store::Store,
    telegram::{Reply, Telegram, Upload},
};
use serde_json::{Value, json};

struct Chats {
    bot: FakeTelegram,
    joined: AtomicBool,
    verified: AtomicUsize,
}

fn input(id: i64, text: &str) -> Value {
    json!({"message":{"message_id":1,"chat":{"id":id,"type":"private"},
        "from":{"id":id,"is_bot":false,"first_name":"演练"},"text":text}})
}

fn selection(id: i64, page: i64, key: &str) -> Value {
    json!({"callback_query":{"id":format!("click-{id}"),"data":key,
        "from":{"id":id,"is_bot":false},"message":{"message_id":page,
        "chat":{"id":id,"type":"private"},"from":{"id":99999,"is_bot":true}}}})
}

fn menu_button(api: &FakeTelegram, user: i64, label: &str) -> (i64, String) {
    let mut menu = None;
    let mut sent = 0;
    for call in api.calls() {
        if call.method == "sendMessage" {
            sent += 1;
        }
        if call.params["chat_id"] != user {
            continue;
        }
        let rows = call.params["reply_markup"]["inline_keyboard"].as_array();
        for key in rows.into_iter().flatten().filter_map(Value::as_array).flatten() {
            if key["text"].as_str().is_some_and(|t| t.contains(label)) {
                let page = call.params["message_id"].as_i64().unwrap_or(sent);
                menu = Some((page, key["callback_data"].as_str().unwrap().to_owned()));
            }
        }
    }
    menu.unwrap()
}

#[tokio::test(start_paused = true)]
async fn 两人并发输入不同账号不能借用对方的确认按钮() -> Result<()> {
    let world = World::new(false, true)?;
    let api = &world.telegram;
    let bot = &world.bot;
    let open = |id| async move {
        bot.handle(&input(id, "/start")).await?;
        bot.handle(&input(id, "𝕏 账号")).await?;
        let (mid, key) = menu_button(api, id, "添加 X");
        bot.handle(&selection(id, mid, &key)).await
    };
    let (a, b) = (401, 402);
    let (one, two) = tokio::join!(open(a), open(b));
    one?;
    two?;
    let (ac, bc) = (input(a, "@cat_one"), input(b, "@cat_two"));
    let (one, two) = tokio::join!(bot.handle(&ac), bot.handle(&bc));
    one?;
    two?;
    let (ma, ka) = menu_button(api, a, "确认添加");
    let (mb, kb) = menu_button(api, b, "确认添加");
    assert_ne!(ka, kb);
    bot.handle(&selection(b, mb, &ka)).await?;
    bot.handle(&selection(a, ma, &kb)).await?;
    let names = || {
        world.store.read(|db| {
            let sql = "SELECT u.telegram_id,s.username FROM workspace_x_sources l
            JOIN workspaces w ON w.id=l.workspace_id JOIN telegram_users u ON u.id=w.personal_owner_user_id
            JOIN x_sources s ON s.id=l.x_source_id ORDER BY u.telegram_id";
            papervane::store::list(db, sql, [], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))
        })
    };
    assert!(names()?.is_empty());
    let (ac, bc) = (selection(a, ma, &ka), selection(b, mb, &kb));
    let (one, two) = tokio::join!(bot.handle(&ac), bot.handle(&bc));
    one?;
    two?;
    assert_eq!(names()?, [(a, "cat_one".to_owned()), (b, "cat_two".to_owned())]);
    for call in api.calls() {
        assert!(!(call.params["chat_id"] == a && call.text().contains("cat_two")));
        assert!(!(call.params["chat_id"] == b && call.text().contains("cat_one")));
    }
    Ok(())
}

impl Telegram for Chats {
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
        Box::pin(async move {
            if method == "getUpdates" {
                return Ok(json!([start(1), start(1), start(2), start(1)]));
            }
            if method == "getChatMember" {
                self.verified.fetch_add(1, Ordering::Relaxed);
                let joined = self.joined.load(Ordering::Relaxed) || params["chat_id"] == -1;
                return Ok(json!({"status":if joined { "member" } else { "left" }, "user":{"id":USER}}));
            }
            self.bot.call(method, params, uploads).await
        })
    }
}

fn start(update_id: i64) -> Value {
    json!({"update_id":update_id, "message":{
        "message_id":update_id, "chat":{"id":USER,"type":"private"},"text":"/start",
        "from":{"id":USER,"is_bot":false,"first_name":"测试用户"}}})
}

fn tap(id: i64) -> Value {
    json!({"callback_query":{"id":"synthetic","data":"membership.check","from":{"id":USER,"is_bot":false},
        "message":{"message_id":id,"from":{"id":99999,"is_bot":true},"chat":{"id":USER,"type":"private"}}}})
}

#[tokio::test(start_paused = true)]
async fn 加入群聊之前不能进菜单且同一验证按钮只核验一次() -> Result<()> {
    let store = Arc::new(Store::in_memory()?);
    let api = Arc::new(Chats {
        bot: FakeTelegram::default(),
        joined: AtomicBool::new(false),
        verified: AtomicUsize::new(0),
    });
    let identity = Identity { id: 99999, username: "demo_bot".into() };
    let gate = JoinGate { channel_id: -1, group_id: -2, channel_url: None, group_url: None };
    let bot = Bot::new(store.clone(), api.clone(), Arc::new(FakeSource::default()), identity, Some(gate));
    let count =
        || store.read(|db| Ok(db.query_row("SELECT count(*) FROM workspaces", [], |r| r.get::<_, i64>(0))?));
    bot.poll().await.unwrap();
    assert_eq!(count()?, 0);
    assert_eq!(api.verified.load(Ordering::Relaxed), 4);
    assert!(api.bot.calls().last().unwrap().text().contains("先加入"));
    bot.poll().await.unwrap();
    bot.handle(&tap(1)).await?;
    assert_eq!(api.verified.load(Ordering::Relaxed), 4);
    for _ in 0..6 {
        bot.handle(&tap(2)).await?;
    }
    assert_eq!(api.verified.load(Ordering::Relaxed), 6);
    assert_eq!(count()?, 0);
    api.joined.store(true, Ordering::Relaxed);
    tokio::time::advance(Duration::from_secs(601)).await;
    bot.handle(&tap(3)).await?;
    assert_eq!(count()?, 0);
    bot.handle(&start(4)).await?;
    bot.handle(&start(5)).await?;
    assert_eq!(count()?, 1);
    assert_eq!(api.verified.load(Ordering::Relaxed), 8);
    assert!(api.bot.calls().last().unwrap().text().contains("Papervane"));
    for _ in 0..15 {
        bot.handle(&tap(2)).await?;
    }
    bot.handle(&input(USER, "/connect")).await?;
    assert!(api.bot.calls().last().unwrap().text().contains("选择频道"));
    assert_eq!(api.verified.load(Ordering::Relaxed), 8);
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 连点只执行一次且过期按钮不占用有效操作的名额() -> Result<()> {
    let world = World::new(true, false)?;
    for _ in 0..4 {
        world.say("/start").await?;
        let (id, _, buttons) = world.screen().unwrap();
        let key = &buttons.iter().find(|(label, _)| label.contains("设置")).unwrap().1;
        for _ in 0..6 {
            world.press_raw(id, key).await?;
        }
    }
    assert_eq!(world.count("editMessageText"), 4);
    assert_eq!(world.count("answerCallbackQuery"), 24);
    world.press("管理员私钥").await?;
    assert!(world.last_reply().contains("平台管理员"));
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 业务额度用完仍可检查状态和查看日志但不能发起新绑定() -> Result<()> {
    let world = World::new(true, false)?;
    world.say("/start").await?;
    for _ in 0..14 {
        world.say("/connect").await?;
    }
    let opened = world.private_messages("点下方「选择频道」").len();
    world.say("🩺 状态").await?;
    assert!(world.last_reply().contains("运行状态"));
    world.press("查看日志").await?;
    assert!(world.last_reply().contains("转发日志"));
    world.say("/connect").await?;
    assert!(world.last_reply().contains("操作太快"));
    assert_eq!(world.private_messages("点下方「选择频道」").len(), opened);
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 连点限流之后换到另一菜单仍有提示且不执行额外业务() -> Result<()> {
    let world = World::new(true, false)?;
    world.say("/start").await?;
    for _ in 0..15 {
        world.say("🏠 主菜单").await?;
    }
    for text in ["/help", "/status", "📊 日志", "/start"] {
        let count = world.count("sendMessage");
        world.say(text).await?;
        assert_eq!(world.count("sendMessage"), count + 1, "{text}");
        assert!(world.last_reply().contains("操作太快"));
        tokio::time::advance(Duration::from_millis(100)).await;
    }
    let count = world.count("sendMessage");
    for _ in 0..50 {
        world.say("/records").await?;
    }
    assert_eq!(world.count("sendMessage"), count);
    tokio::time::advance(Duration::from_secs(11)).await;
    world.say("/records").await?;
    assert!(world.last_reply().contains("转发日志"));
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 菜单限流时切换频道规则和稍后再查状态都有独立提示() -> Result<()> {
    let world = World::new(true, false)?;
    world.say("/start").await?;
    for _ in 0..14 {
        world.say("/connect").await?;
    }
    for text in ["/rules", "/channels", "/sources"] {
        let sent = world.count("sendMessage");
        world.say(text).await?;
        assert_eq!(world.count("sendMessage"), sent + 1, "{text}");
        assert!(world.last_reply().contains("操作太快"));
    }
    tokio::time::advance(Duration::from_secs(10)).await;
    for _ in 0..15 {
        world.say("🏠 主菜单").await?;
    }
    world.say("/status").await?;
    tokio::time::advance(Duration::from_millis(1200)).await;
    world.say("/help").await?;
    let sent = world.count("sendMessage");
    world.say("🩺 状态").await?;
    assert_eq!(world.count("sendMessage"), sent + 1);
    assert!(world.last_reply().contains("操作太快"));
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn 短时反复开首页仍可返回但刷屏及业务请求有独立上限() -> Result<()> {
    let world = World::new(true, false)?;
    for _ in 0..18 {
        world.say("/start").await?;
        assert!(world.last_reply().contains("Papervane"));
        tokio::time::advance(Duration::from_millis(450)).await;
    }
    for _ in 0..100 {
        world.say("/connect").await?;
    }
    let opened = world.private_messages("点下方「选择频道」").len();
    assert!((1..=15).contains(&opened));
    assert_eq!(world.private_messages("操作太快").len(), 1);
    world.say("/start").await?;
    assert!(world.last_reply().contains("Papervane"));
    let sent = world.count("sendMessage");
    for _ in 0..100 {
        world.say("/start").await?;
    }
    assert!(world.count("sendMessage") - sent <= 31);
    tokio::time::advance(Duration::from_secs(11)).await;
    world.say("/start").await?;
    assert!(world.last_reply().contains("Papervane"));
    Ok(())
}
