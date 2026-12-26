//! 频道巡检只核实机器人能否发帖。失权后需要管理员重新绑定，巡检不会重新启用规则。

use std::{sync::Arc, time::Duration};

use anyhow::Result;
use rusqlite::params;
use serde_json::{Value, json};
use tokio::time::{sleep, timeout};

use crate::{
    app::Stop,
    clock,
    delivery::mark_permission_lost,
    store::{IS_ADMIN, Store, exists, find, list, stamp},
    telegram::{Reason, Reply, Telegram, TelegramError},
};

const INTERVAL: i64 = 300;
const STARTUP: Duration = Duration::from_secs(30);
const BATCH: usize = 16;
const GAP: Duration = Duration::from_millis(500);
const TIMEOUT: Duration = Duration::from_secs(8);

/// 绑定、权限变更事件和巡检共用。答复不完整时不能放行，也不能据此暂停现有规则。
pub(crate) fn can_post(member: &Value, id: i64) -> Option<bool> {
    if member["user"]["id"].as_i64() != Some(id) {
        return None;
    }
    match member["status"].as_str()? {
        "creator" => Some(true),
        "administrator" => member["can_post_messages"].as_bool(),
        "member" | "restricted" | "left" | "kicked" => Some(false),
        _ => None,
    }
}

pub async fn run(store: Arc<Store>, telegram: Arc<dyn Telegram>, bot_id: i64, mut stop: Stop) {
    let patrol = Patrol { store: &store, telegram: telegram.as_ref(), bot_id };
    tokio::select! {
        biased;
        _ = stop.wait_for(|stop| *stop) => {}
        () = patrol.watch() => {}
    }
}

struct Patrol<'a> {
    store: &'a Store,
    telegram: &'a dyn Telegram,
    bot_id: i64,
}

struct Binding {
    chat: i64,
    workspace: String,
    version: String,
    checked: Option<String>,
}

impl Patrol<'_> {
    async fn watch(&self) {
        // 进程重启后仍遵守 Telegram 的等待时间；近期已核实的频道由巡检查询跳过。
        loop {
            let wait = self.store.read(|db| {
                let sql = "SELECT next_allowed_at FROM forward_cooldowns WHERE subject = ?1";
                let until = find(db, sql, [self.subject()], |row| stamp(row, 0))?;
                Ok(until.and_then(|at| (at - clock::now()).to_std().ok()).unwrap_or_default())
            });
            match wait {
                Ok(delay) => {
                    sleep(delay.max(STARTUP)).await;
                    break;
                }
                Err(_) => {
                    log::warn!("无法读取频道巡检的等待时间，稍后再试");
                    sleep(STARTUP).await;
                }
            }
        }
        loop {
            if self.sweep().await.is_err() {
                log::warn!("读取巡检频道失败，请检查数据文件");
            }
            sleep(Duration::from_secs(INTERVAL as u64)).await;
        }
    }

    // 给巡检单独留一个名额，不能因此卡住发帖、私聊或其他机器人。
    fn subject(&self) -> String {
        format!("patrol:{}", self.bot_id)
    }

    async fn request(&self, method: &str, params: Value) -> Reply {
        let unknown = TelegramError::Unknown { status: None };
        let result =
            timeout(TIMEOUT, self.telegram.call(method, params, Vec::new())).await.unwrap_or(Err(unknown));
        let wait = match result {
            Err(TelegramError::Rejected { retry_after: Some(seconds @ 1..=86_400), .. }) => seconds,
            Err(TelegramError::Rejected { code: 429, .. }) => 60,
            _ => return result,
        };
        let until = clock::text(clock::now() + clock::seconds(wait));
        let saved = self.store.write(|db| {
            db.execute(
                "INSERT INTO forward_cooldowns (subject, reserved_by, next_allowed_at)
                 VALUES (?1, 'patrol', ?2) ON CONFLICT(subject) DO UPDATE SET
                 next_allowed_at = max(next_allowed_at, excluded.next_allowed_at)",
                params![self.subject(), until],
            )?;
            Ok(())
        });
        if saved.is_err() {
            log::warn!("巡检限流时间写入失败，重启前请等待 {wait} 秒");
        }
        sleep(Duration::from_secs(wait as u64)).await;
        Err(unknown)
    }

    async fn sweep(&self) -> Result<()> {
        let mut cursor = String::new();
        let cutoff = clock::text(clock::now() - clock::seconds(INTERVAL));
        loop {
            let ids: Vec<String> = self.store.read(|db| {
                let sql = "SELECT id FROM telegram_channels WHERE status = 'active' AND bot_can_post
                           AND (last_permission_checked_at IS NULL OR last_permission_checked_at <= ?3)
                           AND (publish_retry_at IS NULL OR publish_retry_at <= ?4)
                           AND id > ?1 ORDER BY id LIMIT ?2";
                list(db, sql, params![cursor, BATCH, cutoff, clock::now_text()], |row| row.get(0))
            })?;
            let done = ids.len() < BATCH;
            for id in ids {
                cursor = id;
                if self.check(&cursor).await.is_err() {
                    log::warn!("本次频道权限检查未完成，将继续检查其他频道");
                }
                sleep(GAP).await;
            }
            if done {
                return Ok(());
            }
        }
    }

    async fn check(&self, id: &str) -> Result<()> {
        // 分批取到的是编号，真正请求前才读取当下的绑定。
        let target = self.store.read(|db| {
            let now = clock::now();
            let sql = "SELECT telegram_chat_id, workspace_id, updated_at, last_permission_checked_at
                       FROM telegram_channels WHERE id = ?1 AND status = 'active' AND bot_can_post
                       AND telegram_chat_id < 0 AND (publish_retry_at IS NULL OR publish_retry_at <= ?2)
                       AND (last_permission_checked_at IS NULL OR last_permission_checked_at <= ?3)";
            find(db, sql, params![id, clock::text(now), clock::text(now - clock::seconds(INTERVAL))], |row| {
                Ok(Binding {
                    chat: row.get(0)?,
                    workspace: row.get(1)?,
                    version: row.get(2)?,
                    checked: row.get(3)?,
                })
            })
        })?;
        let Some(binding) = target else { return Ok(()) };
        let params = json!({"chat_id": binding.chat, "user_id": self.bot_id});
        // 记录请求发起时刻，避免较慢的成功答复掩盖查询期间发生、尚未收到的失权事件。
        let checked = clock::now_text();
        let allowed = match self.request("getChatMember", params).await {
            Ok(member) => can_post(&member, self.bot_id),
            Err(TelegramError::Rejected { code: 400 | 403, reason: Reason::Permission, .. }) => Some(false),
            Err(_) => None,
        };
        let Some(allowed) = allowed else {
            log::warn!("暂时无法核实频道权限，保留现状");
            return Ok(());
        };
        let notices = self.store.write(|db| {
            // 断开、重绑、收到新事件都会使旧结果失效。成功巡检不改变管理页操作版本。
            let changed = db.execute(
                "UPDATE telegram_channels SET last_permission_checked_at = ?6
                 WHERE id = ?1 AND telegram_chat_id = ?2 AND workspace_id = ?3 AND updated_at = ?4
                 AND last_permission_checked_at IS ?5 AND status = 'active' AND bot_can_post",
                params![id, binding.chat, binding.workspace, binding.version, binding.checked, checked],
            )?;
            if changed == 0 || allowed {
                return Ok(Vec::new());
            }
            mark_permission_lost(db, id)
        })?;
        for (recipient, text) in notices {
            sleep(GAP).await;
            if !may_notify(self.store, id, Some(&checked), recipient)? {
                continue;
            }
            let params = json!({"chat_id": recipient, "text": text, "protect_content": true});
            if self.request("sendMessage", params).await.is_err() {
                log::warn!("频道权限提醒未确认送达");
            }
        }
        Ok(())
    }
}

/// 每次私聊提醒前复核绑定、通知偏好和收件人权限。巡检还要确认仍是同一次检查。
pub(crate) fn may_notify(
    store: &Store,
    channel: &str,
    checked: Option<&str>,
    recipient: i64,
) -> Result<bool> {
    let sql = format!(
        "SELECT 1 FROM telegram_channels c JOIN channel_authorizations a ON a.channel_id = c.id
         JOIN telegram_users u ON u.id = a.telegram_user_id
         LEFT JOIN workspace_members m ON m.user_id = u.id AND m.workspace_id = c.workspace_id
         WHERE c.id = ?1 AND c.status = 'permission_lost'
         AND (?2 IS NULL OR c.last_permission_checked_at = ?2)
         AND u.telegram_id = ?3 AND u.telegram_id > 0 AND (m.role IN ('owner','admin') OR {IS_ADMIN})
         AND a.verification_status = 'permission_lost' AND a.telegram_role IN ('creator','administrator')
         AND (coalesce(c.alert_recipient_user_ids,'null') = 'null'
              OR u.id IN (SELECT value FROM json_each(c.alert_recipient_user_ids)))"
    );
    store.read(|db| exists(db, &sql, params![channel, checked, recipient]))
}

#[cfg(test)]
mod tests {
    use std::sync::Mutex;

    use tokio::{sync::watch, time::Instant};

    use super::*;
    use crate::{
        Fut,
        demo::{CHANNEL, USER, World},
        telegram::Upload,
    };

    const BOT: i64 = 99_999;

    async fn ready() -> World {
        let world = World::new(true, false).unwrap();
        world.set_up().await.unwrap();
        world
            .store
            .write(|db| {
                db.execute("UPDATE telegram_channels SET last_permission_checked_at = NULL", [])?;
                Ok(())
            })
            .unwrap();
        world
    }

    fn patrol(world: &World) -> Patrol<'_> {
        Patrol { store: &world.store, telegram: world.telegram.as_ref(), bot_id: BOT }
    }

    fn active(world: &World) -> bool {
        world
            .store
            .read(|db| {
                exists(
                    db,
                    "SELECT 1 FROM telegram_channels c JOIN subscriptions s ON s.channel_id = c.id
                        JOIN channel_authorizations a ON a.channel_id = c.id WHERE c.status = 'active'
                        AND c.bot_can_post AND s.status = 'active' AND a.verification_status = 'verified'",
                    [],
                )
            })
            .unwrap()
    }

    #[test]
    fn 只认对应身份和明确的发布权限() {
        let mut member = json!({"user": {"id": BOT}, "status": "administrator"});
        assert_eq!(can_post(&member, BOT), None);
        member["can_post_messages"] = json!("false");
        assert_eq!(can_post(&member, BOT), None);
        member["can_post_messages"] = json!(false);
        assert_eq!(can_post(&member, BOT), Some(false));
        assert_eq!(can_post(&member, BOT + 1), None);
        member["status"] = json!("creator");
        assert_eq!(can_post(&member, BOT), Some(true));
        member["status"] = json!("invalid");
        assert_eq!(can_post(&member, BOT), None);
    }

    #[tokio::test(start_paused = true)]
    async fn 漏掉失权事件也会停规则且只提醒一次并且不自动恢复() {
        let world = ready().await;
        world.publish("待发送", 0);
        world.collector.run_once().await.unwrap();
        assert_eq!(world.tasks().unwrap(), [("queued".into(), None)]);
        world.set_publishers(&[]);
        let patrol = patrol(&world);
        patrol.sweep().await.unwrap();
        world.set_publishers(&[BOT]);
        patrol.sweep().await.unwrap();
        assert_eq!(world.private_messages("发布权限已丢失").len(), 1);
        assert!(!active(&world));
        assert!(world.store.read(|db| {
            exists(db, "SELECT 1 FROM subscriptions s JOIN telegram_channels c ON c.id = s.channel_id
                        JOIN channel_authorizations a ON a.channel_id = c.id
                        WHERE s.status = 'paused' AND c.status = 'permission_lost' AND NOT c.bot_can_post
                        AND a.verification_status = 'permission_lost' AND c.last_permission_checked_at IS NOT NULL", [])
        }).unwrap());
        world.worker.run_due(10).await.unwrap();
        assert!(world.channel_calls().is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn 发送提醒前核对最新接收偏好() {
        let world = ready().await;
        world.set_publishers(&[]);
        let patrol = patrol(&world);
        let opt_out = async {
            sleep(GAP / 2).await;
            assert!(!active(&world));
            world
                .store
                .write(|db| {
                    db.execute("UPDATE telegram_channels SET alert_recipient_user_ids = '[]'", [])?;
                    Ok(())
                })
                .unwrap();
        };
        let (result, ()) = tokio::join!(patrol.sweep(), opt_out);
        result.unwrap();
        assert!(world.private_messages("发布权限已丢失").is_empty());
    }

    fn event(date: i64, can_post: bool) -> Value {
        json!({"my_chat_member": {
            "date": date, "chat": {"type": "channel", "id": CHANNEL},
            "new_chat_member": {"status": "administrator", "user": {"id": BOT}, "can_post_messages": can_post}
        }})
    }

    #[tokio::test(start_paused = true)]
    async fn 权限变更提醒不能泄露给已离开的历史授权人() {
        for (change, expected) in [
            ("UPDATE telegram_users SET is_platform_admin=0; DELETE FROM workspace_members", 0),
            ("UPDATE telegram_users SET is_platform_admin=0; UPDATE workspace_members SET role='viewer'", 0),
            ("UPDATE channel_authorizations SET telegram_role='member'", 0),
            ("UPDATE telegram_channels SET alert_recipient_user_ids='[]'", 0),
            ("UPDATE telegram_users SET is_platform_admin=0", 1),
            ("DELETE FROM workspace_members", 1),
        ] {
            let world = ready().await;
            world.store.write(|db| Ok(db.execute_batch(change)?)).unwrap();
            world.bot.handle(&event(clock::now().timestamp(), false)).await.unwrap();
            assert!(!active(&world));
            assert_eq!(world.private_messages("发布权限已丢失").len(), expected, "{change}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn 重绑后和旧巡检都不能补发提醒() {
        let world = ready().await;
        world.bot.handle(&event(clock::now().timestamp(), false)).await.unwrap();
        let store = &world.store;
        let (id, checked): (String, String) = store
            .read(|db| {
                let sql = "SELECT id, last_permission_checked_at FROM telegram_channels";
                Ok(db.query_row(sql, [], |row| Ok((row.get(0)?, row.get(1)?)))?)
            })
            .unwrap();
        assert!(may_notify(store, &id, Some(&checked), USER).unwrap());
        assert!(!may_notify(store, &id, Some("2000-01-01 00:00:00.000000"), USER).unwrap());
        store
            .write(|db| {
                db.execute("UPDATE telegram_channels SET status='active', bot_can_post=1", [])?;
                Ok(())
            })
            .unwrap();
        assert!(!may_notify(store, &id, None, USER).unwrap());
    }

    #[tokio::test(start_paused = true)]
    async fn 投递被拒也不能提醒已失去空间权限的人() {
        let world = ready().await;
        world.publish("测试权限", 0);
        world.collector.run_once().await.unwrap();
        world
            .store
            .write(|db| {
                db.execute_batch(
                    "UPDATE telegram_users SET is_platform_admin=0; DELETE FROM workspace_members",
                )?;
                Ok(())
            })
            .unwrap();
        world.script([Some(TelegramError::Rejected {
            code: 403,
            reason: Reason::Permission,
            retry_after: None,
        })]);
        world.worker.run_due(10).await.unwrap();
        assert_eq!(world.channel_calls().len(), 1);
        assert!(!active(&world));
        assert!(world.private_messages("发布权限已丢失").is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn 在途答复不覆盖新的绑定和权限事件() {
        for rebind in [false, true] {
            let world = ready().await;
            world.set_publishers(&[]);
            world.slow_down(Duration::from_secs(3));
            let patrol = patrol(&world);
            let update = async {
                sleep(Duration::from_secs(1)).await;
                if rebind {
                    world
                        .store
                        .write(|db| {
                            let rebound = clock::text(clock::now() + clock::seconds(1));
                            db.execute("UPDATE telegram_channels SET updated_at = ?1", [rebound])?;
                            Ok(())
                        })
                        .unwrap();
                } else {
                    world.bot.handle(&event(clock::now().timestamp(), true)).await.unwrap();
                }
            };
            let (result, ()) = tokio::join!(patrol.sweep(), update);
            result.unwrap();
            assert!(active(&world));
            assert!(world.private_messages("发布权限已丢失").is_empty());
        }
    }

    #[tokio::test(start_paused = true)]
    async fn 补收权限事件按发生顺序处理且晚到的旧事件无效() {
        let world = ready().await;
        let now = clock::now().timestamp();
        world.bot.handle(&event(now - 90, true)).await.unwrap();
        world.bot.handle(&event(now - 120, false)).await.unwrap();
        assert!(active(&world));
        world.bot.handle(&event(now - 60, false)).await.unwrap();
        assert!(!active(&world));
        assert_eq!(world.private_messages("发布权限已丢失").len(), 1);
    }

    #[derive(Default)]
    struct Probe(Mutex<Vec<(i64, Instant)>>);

    impl Telegram for Probe {
        fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
            assert!(uploads.is_empty());
            assert_eq!(method, "getChatMember");
            assert_eq!(params["user_id"], BOT);
            let chat = params["chat_id"].as_i64().unwrap();
            self.0.lock().unwrap().push((chat, Instant::now()));
            Box::pin(async move {
                match chat {
                    -1 => std::future::pending().await,
                    -2 => Err(TelegramError::Unknown { status: Some(403) }),
                    -3 => Err(TelegramError::NotSent),
                    -4 => Ok(json!({"user": {"id": 1}, "status": "kicked"})),
                    -5 => Ok(json!({"user": {"id": BOT}, "status": "administrator"})),
                    -6 => {
                        Err(TelegramError::Rejected { code: 400, reason: Reason::Other, retry_after: None })
                    }
                    -7 => Err(TelegramError::Rejected {
                        code: 429,
                        reason: Reason::Other,
                        retry_after: Some(120),
                    }),
                    -8 => {
                        Err(TelegramError::Rejected { code: 429, reason: Reason::Other, retry_after: None })
                    }
                    -9 => Err(TelegramError::Rejected {
                        code: 403,
                        reason: Reason::Permission,
                        retry_after: None,
                    }),
                    _ => {
                        Ok(json!({"user": {"id": BOT}, "status": "administrator", "can_post_messages": true}))
                    }
                }
            })
        }
    }

    fn channels(ids: impl IntoIterator<Item = i64>) -> Arc<Store> {
        let store = Arc::new(Store::in_memory().unwrap());
        store
            .write(|db| {
                let now = clock::now_text();
                db.execute(
                    "INSERT INTO workspaces (id,name,created_at,updated_at) VALUES ('w','测试',?1,?1)",
                    [&now],
                )?;
                for id in ids {
                    db.execute(
                        "INSERT INTO telegram_channels
                     (id,workspace_id,telegram_chat_id,title,status,bot_can_post,created_at,updated_at)
                     VALUES (?1,'w',?2,'测试','active',1,?3,?3)",
                        params![format!("{id:03}"), -id, now],
                    )?;
                }
                Ok(())
            })
            .unwrap();
        store
    }

    #[tokio::test(start_paused = true)]
    async fn 超时和坏响应不误停且限流后能继续下一批() {
        let store = channels(1..=20);
        let api = Probe::default();
        let patrol = Patrol { store: &store, telegram: &api, bot_id: BOT };
        patrol.sweep().await.unwrap();
        let calls = api.0.lock().unwrap();
        assert_eq!(calls.len(), 20);
        assert_eq!(calls[19].0, -20);
        assert!(calls[1].1 - calls[0].1 >= TIMEOUT);
        assert!(calls[7].1 - calls[6].1 >= Duration::from_secs(120));
        assert!(calls[8].1 - calls[7].1 >= Duration::from_secs(60));
        store
            .read(|db| {
                let sql = "SELECT telegram_chat_id FROM telegram_channels WHERE status != 'active'";
                assert_eq!(list(db, sql, [], |row| row.get::<_, i64>(0))?, [-9]);
                let sql = "SELECT count(*) FROM telegram_channels WHERE last_permission_checked_at IS NULL";
                assert_eq!(db.query_row(sql, [], |row| row.get::<_, i64>(0))?, 8);
                Ok(())
            })
            .unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn 跳过新绑定和限流中的频道且不重复检查() {
        let store = channels(10..=12);
        let api = Probe::default();
        store
            .write(|db| {
                db.execute(
                "UPDATE telegram_channels SET last_permission_checked_at = ?1 WHERE telegram_chat_id = -10",
                [clock::now_text()],
            )?;
                db.execute(
                    "UPDATE telegram_channels SET publish_retry_at = ?1 WHERE telegram_chat_id = -11",
                    [clock::text(clock::now() + clock::seconds(60))],
                )?;
                Ok(())
            })
            .unwrap();
        let patrol = Patrol { store: &store, telegram: &api, bot_id: BOT };
        patrol.sweep().await.unwrap();
        patrol.sweep().await.unwrap();
        let calls = api.0.lock().unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].0, -12);
    }

    #[tokio::test(start_paused = true)]
    async fn 启动等待且停机重启不会跳过限流() {
        let store = channels([7]);
        let api = Arc::new(Probe::default());
        for restart in [false, true] {
            let (tx, stop) = watch::channel(false);
            let inspect = async {
                sleep(STARTUP - GAP).await;
                assert_eq!(api.0.lock().unwrap().len(), usize::from(restart));
                sleep(Duration::from_secs(2)).await;
                assert_eq!(api.0.lock().unwrap().len(), 1);
                tx.send(true).unwrap();
            };
            tokio::join!(run(store.clone(), api.clone(), BOT, stop), inspect);
        }
        let calls = api.0.lock().unwrap();
        assert_eq!(calls[0].0, -7);
        assert!(Instant::now() - calls[0].1 < Duration::from_secs(120));
    }
}
