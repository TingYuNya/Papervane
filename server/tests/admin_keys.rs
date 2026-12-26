//! 模拟多位用户私聊同一机器人。只从「设置」进入，不在测试中直接调用发放和兑换函数。

use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use papervane::{
    Fut,
    bot::{Bot, Identity},
    clock,
    demo::{FakeSource, FakeTelegram, USER, World},
    source::{Page, PostSource, Query, SourceError, XUser},
    store::{Sender, ensure_personal_workspace, grant_owner, upsert_user, user_by_telegram},
    telegram::{Reason, Reply, Telegram, TelegramError, Upload},
};
use rusqlite::params;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::sync::Notify;

fn setup() -> World {
    let world = World::new(true, false).unwrap();
    world
        .store
        .write(|db| {
            for id in [USER, 502, 503, 504, 505] {
                let sender = Sender { id, first_name: "测试".into(), last_name: None, username: None };
                let user = upsert_user(db, &sender)?;
                ensure_personal_workspace(db, &user, &sender)?;
            }
            Ok(())
        })
        .unwrap();
    world
}

fn admin(w: &World, id: i64) -> bool {
    w.store.read(|db| Ok(user_by_telegram(db, id)?.unwrap().admin)).unwrap()
}

fn count(w: &World, sql: &str) -> i64 {
    w.store.read(|db| Ok(db.query_row(sql, [], |row| row.get(0))?)).unwrap()
}

fn message(id: i64, text: &str) -> Value {
    json!({"message": {
        "message_id": 8001, "from": {"id": id, "is_bot": false},
        "chat": {"id": id, "type": "private"}, "text": text
    }})
}

fn callback(w: &World, id: i64, label: &str) -> Value {
    let (mid, _, buttons) = w.screen().unwrap();
    let (_, data) = buttons
        .into_iter()
        .find(|(name, _)| name.contains(label))
        .unwrap_or_else(|| panic!("缺少按钮 {label}"));
    json!({"callback_query": {
        "from": {"id": id, "is_bot": false}, "id": "test", "data": data,
        "message": {"message_id": mid, "chat": {"id": id, "type": "private"},
                    "from": {"id": 99999, "is_bot": true}}
    }})
}

async fn handle(w: &World, update: Value) {
    tokio::time::advance(Duration::from_secs(1)).await;
    w.bot.handle(&update).await.unwrap();
}

async fn press(w: &World, id: i64, label: &str) {
    handle(w, callback(w, id, label)).await;
}

async fn menu(w: &World, id: i64) {
    handle(w, message(id, "/start")).await;
    press(w, id, "设置").await;
    press(w, id, "管理员私钥").await;
}

async fn manage(w: &World, id: i64) {
    menu(w, id).await;
    press(w, id, "私钥管理").await;
}

fn last_secret(w: &World) -> String {
    let call = w.telegram.calls().pop().unwrap();
    assert_eq!(call.method, "sendMessage");
    assert_eq!(call.params["protect_content"], true);
    let button = &call.params["reply_markup"]["inline_keyboard"][0][0];
    let code = button["copy_text"]["text"].as_str().unwrap();
    assert!(button["callback_data"].is_null());
    assert!(!call.text().contains(code));
    code.to_owned()
}

async fn issue(w: &World, id: i64, duration: &str) -> String {
    manage(w, id).await;
    press(w, id, duration).await;
    press(w, id, "确认生成").await;
    last_secret(w)
}

async fn redeem(w: &World, id: i64, code: &str) {
    menu(w, id).await;
    handle(w, message(id, code)).await;
}

async fn foreign_confirmation(w: &World) -> Value {
    w.store
        .write(|db| {
            let uid = user_by_telegram(db, 503)?.unwrap().id;
            db.execute("UPDATE workspaces SET name = '同事空间' WHERE personal_owner_user_id = ?1", [uid])?;
            Ok(())
        })
        .unwrap();
    let code = issue(w, USER, "1 天").await;
    redeem(w, 502, &code).await;
    handle(w, message(502, "/spaces")).await;
    press(w, 502, "同事空间").await;
    handle(w, message(502, "/sources")).await;
    press(w, 502, "添加 X 账号").await;
    handle(w, message(502, "@demo_x")).await;
    let text = w.screen().unwrap().1;
    assert!(text.contains("同事空间") && text.contains("@demo_x"));
    callback(w, 502, "确认添加")
}

async fn revoke_access(w: &World) {
    manage(w, USER).await;
    press(w, USER, "已生效").await;
    press(w, USER, "确认撤销").await;
    assert!(!admin(w, 502));
}

fn source_owners(w: &World) -> Vec<(i64, String)> {
    let sql = "SELECT u.telegram_id, x.username FROM workspace_x_sources s
        JOIN workspaces w ON w.id = s.workspace_id JOIN telegram_users u ON u.id = w.personal_owner_user_id
        JOIN x_sources x ON x.id = s.x_source_id";
    w.store.read(|db| papervane::store::list(db, sql, [], |row| Ok((row.get(0)?, row.get(1)?)))).unwrap()
}

async fn check_no_addition(w: &World) {
    let owners = source_owners(w);
    assert!(owners.is_empty(), "撤权后错误写入了以下用户的空间 {owners:?}");
    assert_eq!(count(w, "SELECT count(*) FROM x_sources"), 0);
    assert_eq!(count(w, "SELECT count(*) FROM audit_logs WHERE action = 'x_source.create'"), 0);
    handle(w, message(502, "/start")).await;
    let (_, text, buttons) = w.screen().unwrap();
    assert!(text.contains("Papervane") && !text.contains("同事空间"));
    assert!(!buttons.iter().any(|(name, _)| name.contains("切换空间")));
    handle(w, message(502, "/sources")).await;
    press(w, 502, "添加 X 账号").await;
    handle(w, message(502, "@demo_y")).await;
    press(w, 502, "确认添加").await;
    assert_eq!(source_owners(w), [(502, "demo_y".to_owned())]);
}

#[tokio::test(start_paused = true)]
async fn 撤权后旧确认不能转而写入自己的空间() {
    let w = setup();
    let confirm = foreign_confirmation(&w).await;
    revoke_access(&w).await;
    handle(&w, confirm).await;
    check_no_addition(&w).await;
}

struct PausedLookup {
    inner: Arc<FakeSource>,
    started: Notify,
    resume: Notify,
}

impl PostSource for PausedLookup {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
        Box::pin(async move {
            if username == "demo_x" {
                self.started.notify_one();
                self.resume.notified().await;
            }
            self.inner.lookup(username).await
        })
    }

    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
        self.inner.timeline(query)
    }
}

#[tokio::test(start_paused = true)]
async fn 账号查询无回应也能在私聊继续操作且后台可恢复核实() {
    let mut w = World::new(true, false).unwrap();
    w.set_up().await.unwrap();
    let source = Arc::new(PausedLookup { inner: w.source(), started: Notify::new(), resume: Notify::new() });
    let me = Identity { id: 99999, username: "demo_bot".into() };
    w.bot = Bot::new(w.store.clone(), w.telegram.clone(), source.clone(), me, None);
    w.say("𝕏 账号").await.unwrap();
    w.press("添加 X 账号").await.unwrap();
    w.say("@demo_x").await.unwrap();
    tokio::time::timeout(Duration::from_secs(10), w.press("确认添加"))
        .await
        .expect("私聊被查询卡住")
        .unwrap();
    assert!(w.last_reply().contains("稍后会自动核实"));
    w.say("🩺 状态").await.unwrap();
    assert!(w.last_reply().contains("运行状态"));
    let pending = || count(&w, "SELECT count(*) FROM x_sources WHERE status = 'pending_verification'");
    assert_eq!(pending(), 1);
    let worker = papervane::collector::Collector::new(w.store.clone(), source.clone(), Duration::ZERO);
    w.publish("其他账号正常", 0);
    let check = async {
        tokio::time::sleep(Duration::from_secs(1)).await;
        assert_eq!(w.tasks().unwrap().len(), 1, "健康账号不能排在卡住的补核实之后");
    };
    let round = tokio::time::timeout(Duration::from_secs(151), worker.run_once());
    let (queued, _) = tokio::join!(round, check);
    let queued = queued.expect("补核实不能一直卡住采集").unwrap();
    assert_eq!(queued, 1);
    assert_eq!(pending(), 1);
    source.resume.notify_one();
    worker.run_once().await.unwrap();
    assert_eq!(pending(), 0);
    assert_eq!(w.tasks().unwrap().len(), 1);
}

#[tokio::test(start_paused = true)]
async fn 查询资料期间撤权不能在原空间落库() {
    let mut w = setup();
    let source = Arc::new(PausedLookup { inner: w.source(), started: Notify::new(), resume: Notify::new() });
    let me = Identity { id: 99999, username: "demo_bot".into() };
    w.bot = Bot::new(w.store.clone(), w.telegram.clone(), source.clone(), me, None);
    let confirm = foreign_confirmation(&w).await;
    let revoke = async {
        source.started.notified().await;
        revoke_access(&w).await;
        source.resume.notify_one();
    };
    tokio::time::timeout(Duration::from_secs(60), async {
        tokio::join!(handle(&w, confirm), revoke);
    })
    .await
    .expect("模拟查询未进入预期的撤权时机");
    check_no_addition(&w).await;
}

struct FaultApi {
    inner: Arc<FakeTelegram>,
    prompt_error: Option<TelegramError>,
    attempted: AtomicBool,
    deletion: Value,
}

impl Telegram for FaultApi {
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
        Box::pin(async move {
            if let Some(error) = self.prompt_error
                && matches!(method, "editMessageText" | "sendMessage")
                && params["text"].as_str().is_some_and(|text| text.contains("pvadmin_"))
            {
                if method == "editMessageText" {
                    self.attempted.store(true, Ordering::Relaxed);
                }
                // 即使尝试另发一条，也没有新提示送达。
                return Err(error);
            }
            let result = self.inner.call(method, params, uploads).await?;
            Ok(if method == "deleteMessage" { self.deletion.clone() } else { result })
        })
    }
}

fn inject(w: &mut World, prompt_error: Option<TelegramError>, deletion: Value) -> Arc<FaultApi> {
    let api = Arc::new(FaultApi {
        inner: w.telegram.clone(),
        prompt_error,
        attempted: AtomicBool::new(false),
        deletion,
    });
    let me = Identity { id: 99999, username: "demo_bot".into() };
    w.bot = Bot::new(w.store.clone(), api.clone(), w.source(), me, None);
    api
}

#[tokio::test(start_paused = true)]
async fn 兑换提示未送达不能开启兑换或消耗私钥() {
    for error in [
        TelegramError::Rejected { code: 429, reason: Reason::Other, retry_after: Some(10) },
        TelegramError::NotSent,
        TelegramError::Unknown { status: None },
    ] {
        let mut w = setup();
        let code = issue(&w, USER, "7 天").await;
        let api = inject(&mut w, Some(error), json!(true));
        menu(&w, 502).await;
        assert!(api.attempted.load(Ordering::Relaxed));
        handle(&w, message(502, &code)).await;
        assert!(!admin(&w, 502), "{error:?}");
        assert_eq!(
            count(&w, "SELECT count(*) FROM forward_keys WHERE redeemed_at IS NULL AND revoked_at IS NULL"),
            1
        );
        inject(&mut w, None, json!(true));
        redeem(&w, 502, &code).await;
        assert!(admin(&w, 502));
    }
}

#[tokio::test(start_paused = true)]
async fn 删除回执为假或空值时提示手动清理() {
    for result in [json!(false), Value::Null] {
        let mut w = setup();
        let code = issue(&w, USER, "1 天").await;
        inject(&mut w, None, result);
        handle(&w, message(502, &code)).await;
        assert_eq!(w.count("deleteMessage"), 1);
        let calls = w.telegram.calls();
        let notice = calls.last().unwrap().text();
        assert!(notice.contains("手动删除"));
        assert!(!notice.contains("已删除") && !notice.contains(&code));
        assert!(!admin(&w, 502));
    }
}

#[tokio::test(start_paused = true)]
async fn 五种期限均从兑换开始且仅可兑换一次() {
    for days in [Some(1), Some(7), Some(30), Some(90), None] {
        let w = setup();
        let label = days.map_or("永久".to_owned(), |d| format!("{d} 天"));
        let code = issue(&w, USER, &label).await;
        assert!(code.starts_with("pvadmin_"));
        redeem(&w, 502, &code).await;
        assert!(admin(&w, 502));
        assert!(w.screen().unwrap().1.contains("已获得平台管理员权限"));
        redeem(&w, 503, &code).await;
        assert!(!admin(&w, 503));
        assert!(w.screen().unwrap().1.contains("已使用"));
        assert_eq!(w.count("deleteMessage"), 2);
        assert_eq!(w.telegram.calls().iter().filter(|c| c.params.to_string().contains(&code)).count(), 1);
        w.store
            .read(|db| {
                let sql =
                    "SELECT token_hash, created_at, redeem_before, redeemed_at, expires_at FROM forward_keys";
                let (hash, created, deadline, used, expiry) = db.query_row(sql, [], |r| {
                    use papervane::store::{optional_stamp, stamp};
                    Ok((
                        r.get::<_, String>(0)?,
                        stamp(r, 1)?,
                        stamp(r, 2)?,
                        stamp(r, 3)?,
                        optional_stamp(r, 4)?,
                    ))
                })?;
                assert_eq!(hash, format!("{:x}", Sha256::digest(&code)));
                assert_eq!(deadline - created, chrono::Duration::days(7));
                assert_eq!(expiry, days.map(|d| used + chrono::Duration::days(d)));
                Ok(())
            })
            .unwrap();
        assert_eq!(count(&w, "SELECT count(*) FROM audit_logs WHERE target_id LIKE '%pvadmin%'"), 0);
    }
}

#[tokio::test(start_paused = true)]
async fn 定向私钥不因误发或删除定向前缀而被他人领取() {
    let w = setup();
    manage(&w, USER).await;
    press(&w, USER, "永久").await;
    press(&w, USER, "指定领取人").await;
    handle(&w, message(USER, "502")).await;
    assert!(w.last_reply().contains("仅 Telegram 用户 502"));
    press(&w, USER, "确认生成").await;
    let code = last_secret(&w);
    assert!(code.starts_with("pvadmin_user."));
    w.store
        .read(|db| {
            let hash: String = db.query_row("SELECT token_hash FROM forward_keys", [], |r| r.get(0))?;
            assert_eq!(hash, format!("{:x}", Sha256::digest(format!("{code}:502"))));
            Ok(())
        })
        .unwrap();
    redeem(&w, 503, &code).await;
    redeem(&w, 503, &code.replace("user.", "")).await;
    assert!(!admin(&w, 503));
    redeem(&w, 502, &code).await;
    assert!(admin(&w, 502));
}

#[tokio::test(start_paused = true)]
async fn 错误领取人不会生成无记名私钥() {
    let w = setup();
    for value in ["4242", "0", "0502", "５０２", "+502", "@nobody", "4503599627370496"] {
        manage(&w, USER).await;
        press(&w, USER, "1 天").await;
        press(&w, USER, "指定领取人").await;
        handle(&w, message(USER, value)).await;
        assert!(w.last_reply().contains("数字 ID"));
    }
    assert_eq!(count(&w, "SELECT count(*) FROM forward_keys"), 0);
}

#[tokio::test(start_paused = true)]
async fn 伪造点击重放转发和误发均不能授权() {
    let w = setup();
    manage(&w, USER).await;
    press(&w, USER, "7 天").await;
    let confirm = callback(&w, USER, "确认生成");
    for (path, bad) in [
        ("/callback_query/message/chat/type", json!("group")),
        ("/callback_query/from/id", json!(502)),
        ("/callback_query/message/from/id", json!(502)),
        ("/callback_query/message/message_id", json!(0)),
    ] {
        let mut forged = confirm.clone();
        *forged.pointer_mut(path).unwrap() = bad;
        handle(&w, forged).await;
    }
    assert_eq!(count(&w, "SELECT count(*) FROM forward_keys"), 0);
    handle(&w, confirm.clone()).await;
    let code = last_secret(&w);
    handle(&w, confirm).await;
    assert_eq!(count(&w, "SELECT count(*) FROM forward_keys"), 1);
    handle(&w, message(502, &code)).await;
    for field in ["forward_origin", "via_bot", "sender_chat", "forward_date"] {
        menu(&w, 502).await;
        let mut update = message(502, &code);
        update["message"][field] = json!(1);
        handle(&w, update).await;
    }
    assert_eq!(w.count("deleteMessage"), 5);
    assert!(!admin(&w, 502));
    redeem(&w, 502, &code).await;
    assert!(admin(&w, 502));
}

#[tokio::test(start_paused = true)]
async fn 下级期限受限且级联撤销只影响本分支() {
    let w = setup();
    let root = issue(&w, USER, "1 天").await;
    press(&w, USER, "撤销这把私钥").await;
    let stale = callback(&w, USER, "确认撤销");
    redeem(&w, 502, &root).await;
    handle(&w, stale).await;
    assert!(w.last_reply().contains("状态已变化"));
    assert!(admin(&w, 502));
    let sibling = issue(&w, USER, "永久").await;
    manage(&w, 502).await;
    let (_, text, buttons) = w.screen().unwrap();
    assert!(text.contains("暂无记录"));
    assert!(!buttons.iter().any(|(name, _)| name == "永久"));
    press(&w, 502, "90 天").await;
    assert!(w.screen().unwrap().1.contains("不晚于"));
    press(&w, 502, "确认生成").await;
    let child = last_secret(&w);
    redeem(&w, 503, &child).await;
    let pending = issue(&w, 503, "30 天").await;
    assert_eq!(
        count(
            &w,
            "SELECT count(*) FROM forward_keys k JOIN forward_keys p ON k.parent_key_id = p.id
        WHERE k.redeem_before = p.expires_at AND (k.redeemed_at IS NULL OR k.expires_at = p.expires_at)"
        ),
        2
    );
    manage(&w, 502).await;
    assert!(w.screen().unwrap().1.contains("用户 503"));
    press(&w, 502, "已生效").await;
    press(&w, 502, "确认撤销").await;
    assert!(admin(&w, 502));
    assert!(!admin(&w, 503));
    assert_eq!(count(&w, "SELECT count(*) FROM forward_keys WHERE revoked_at IS NOT NULL"), 2);
    redeem(&w, 504, &pending).await;
    assert!(!admin(&w, 504));
    redeem(&w, 504, &sibling).await;
    assert!(admin(&w, 504));
}

#[tokio::test(start_paused = true)]
async fn 旧确认不能继承新授权且旧发放人不能继续授权() {
    let w = setup();
    let first = issue(&w, USER, "1 天").await;
    redeem(&w, 502, &first).await;
    let second = issue(&w, USER, "7 天").await;
    manage(&w, 502).await;
    press(&w, 502, "30 天").await;
    let stale = callback(&w, 502, "确认生成");
    // 在另一终端改变授权，保留原会话中尚未点击的确认。
    w.store
        .write(|db| {
            let now = clock::now_text();
            db.execute("UPDATE forward_keys SET revoked_at = ?1 WHERE redeemed_at IS NOT NULL", [&now])?;
            db.execute(
                "UPDATE forward_keys SET redeemed_at = ?1, redeemed_by_user_id =
            (SELECT id FROM telegram_users WHERE telegram_id = 502) WHERE redeemed_at IS NULL",
                [&now],
            )?;
            Ok(())
        })
        .unwrap();
    handle(&w, stale).await;
    assert_eq!(count(&w, "SELECT count(*) FROM forward_keys"), 2);
    let pending = issue(&w, USER, "永久").await;
    w.store.write(|db| grant_owner(db, 505)).unwrap();
    redeem(&w, 503, &pending).await;
    redeem(&w, 503, &second).await;
    assert!(!admin(&w, 503));
}

#[tokio::test(start_paused = true)]
async fn 错误次数写入数据库按用户限流并拒绝过期与演示身份() {
    let w = setup();
    let code = issue(&w, USER, "7 天").await;
    let invalid = format!("pvadmin_{}", "_".repeat(43));
    for _ in 0..5 {
        redeem(&w, 502, &invalid).await;
    }
    redeem(&w, 502, &code).await;
    assert!(!admin(&w, 502));
    assert!(w.telegram.calls().last().unwrap().text().contains("10 分钟"));
    assert_eq!(count(&w, "SELECT count(*) FROM audit_logs WHERE action = 'platform.key.invalid'"), 5);
    w.store
        .write(|db| {
            db.execute(
                "INSERT INTO audit_logs(id, actor_user_id, action, created_at)
            SELECT 'demo', id, 'auth.demo.login', ?1 FROM telegram_users WHERE telegram_id = 503",
                params![clock::now_text()],
            )?;
            Ok(())
        })
        .unwrap();
    redeem(&w, 503, &code).await;
    assert!(!admin(&w, 503));
    redeem(&w, 504, &code).await;
    assert!(admin(&w, 504));
    let pending = issue(&w, USER, "1 天").await;
    w.store
        .write(|db| {
            db.execute(
                "UPDATE forward_keys SET redeem_before = ?1 WHERE redeemed_at IS NULL",
                [clock::now_text()],
            )?;
            Ok(())
        })
        .unwrap();
    redeem(&w, 505, &pending).await;
    assert!(!admin(&w, 505));
}

fn add_pending_access(w: &World) {
    w.store
        .write(|db| {
            let now = clock::now_text();
            let future = clock::text(clock::now() + clock::seconds(600));
            for id in [502, 503] {
                let uid = user_by_telegram(db, id)?.unwrap().id;
                db.execute(
                    "INSERT INTO web_sessions (id, user_id, token_hash, expires_at, created_at)
                 VALUES (?1, ?2, ?1, ?3, ?4)",
                    params![id.to_string(), uid, future, now],
                )?;
                db.execute(
                    "INSERT INTO channel_binding_requests (id, request_id, workspace_id,
                 requested_by_user_id, expires_at, created_at)
                 SELECT ?1, ?1, id, ?2, ?3, ?4 FROM workspaces WHERE personal_owner_user_id = ?2",
                    params![id, uid, future, now],
                )?;
            }
            Ok(())
        })
        .unwrap();
}

#[tokio::test(start_paused = true)]
async fn 兑换和撤销同时清理当事人的网页会话和待确认绑定() {
    let w = setup();
    let code = issue(&w, USER, "永久").await;
    menu(&w, 502).await;
    add_pending_access(&w);
    handle(&w, message(502, &code)).await;
    let check = || {
        assert_eq!(count(&w, "SELECT count(*) FROM web_sessions WHERE revoked_at IS NULL AND id = '503'"), 1);
        assert_eq!(
            count(&w, "SELECT count(*) FROM web_sessions WHERE revoked_at IS NOT NULL AND id = '502'"),
            1
        );
        assert_eq!(
            count(
                &w,
                "SELECT count(*) FROM channel_binding_requests WHERE
            (request_id = 502 AND expires_at <= datetime('now','+1 minute')) OR
            (request_id = 503 AND expires_at > datetime('now','+1 minute'))"
            ),
            2
        );
    };
    check();
    assert!(admin(&w, 502));
    w.store
        .write(|db| {
            db.execute_batch("DELETE FROM web_sessions; DELETE FROM channel_binding_requests;")?;
            Ok(())
        })
        .unwrap();
    add_pending_access(&w);
    manage(&w, USER).await;
    press(&w, USER, "已生效").await;
    press(&w, USER, "确认撤销").await;
    assert!(!admin(&w, 502));
    check();
}

#[tokio::test(start_paused = true)]
async fn 兑换只唤醒本人的普通冷却任务() {
    let w = setup();
    w.set_up().await.unwrap();
    let first = w.publish("等待冷却", 0);
    let second = w.publish("网络重试", 0);
    w.collector.run_once().await.unwrap();
    w.store
        .write(|db| {
            let uid = user_by_telegram(db, 502)?.unwrap().id;
            db.execute("UPDATE subscriptions SET created_by_user_id = ?1", [uid])?;
            for (post, reason) in [(first, "forward_cooldown"), (second, "telegram_429")] {
                let updated = db.execute(
                    "UPDATE delivery_tasks SET last_error_code = ?1, next_attempt_at = ?2
                WHERE post_id = (SELECT id FROM x_posts WHERE x_post_id = ?3)",
                    params![reason, clock::text(clock::now() + clock::seconds(300)), post],
                )?;
                assert_eq!(updated, 1);
            }
            Ok(())
        })
        .unwrap();
    let other = issue(&w, USER, "1 天").await;
    redeem(&w, 503, &other).await;
    assert_eq!(count(&w, "SELECT count(*) FROM delivery_tasks WHERE next_attempt_at IS NOT NULL"), 2);
    let code = issue(&w, USER, "1 天").await;
    redeem(&w, 502, &code).await;
    assert_eq!(
        count(
            &w,
            "SELECT count(*) FROM delivery_tasks WHERE next_attempt_at IS NULL
        AND last_error_code IS NULL"
        ),
        1
    );
    assert_eq!(
        count(
            &w,
            "SELECT count(*) FROM delivery_tasks WHERE next_attempt_at IS NOT NULL
        AND last_error_code = 'telegram_429'"
        ),
        1
    );
}

#[tokio::test(start_paused = true)]
async fn 分页记录不泄露私钥且可撤销待领取项() {
    let w = setup();
    for _ in 0..7 {
        issue(&w, USER, "7 天").await;
    }
    manage(&w, USER).await;
    let first = w.last_reply();
    assert_eq!(first.matches("待兑换").count(), 6);
    assert!(!first.contains("pvadmin_"));
    press(&w, USER, "下一页").await;
    assert_eq!(w.last_reply().matches("待兑换").count(), 1);
    press(&w, USER, "上一页").await;
    assert_eq!(first, w.last_reply());
    press(&w, USER, "待兑换").await;
    press(&w, USER, "确认撤销").await;
    assert_eq!(count(&w, "SELECT count(*) FROM forward_keys WHERE revoked_at IS NOT NULL"), 1);
}
