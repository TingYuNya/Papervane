//! 发送间隔：普通用户每个账号 5 分钟一帖，以及 Telegram 要求某个频道等待的时间。
//!
//! 名额记在数据文件里，重启后依然有效。`forward_cooldowns.reserved_by` 写明是哪个任务的第几次尝试占用的，
//! 这样释放时只会释放自己的名额。

use anyhow::Result;
use rusqlite::{Connection, params};

use super::task::Task;
use crate::{
    clock::{self, Stamp},
    rules::OWNER,
    store::{self, IS_ADMIN, exists, find},
};

const INTERVAL_SECONDS: i64 = 300;

/// 别名为 `r`、`w` 的规则是否与某个名额同属一人。`?1` 填名额主体。
fn same_owner() -> String {
    format!("coalesce('user:' || {OWNER}, 'workspace:' || w.id) = ?1")
}

fn token(task: &Task) -> String {
    format!("post:{}:{}", task.id, task.attempt)
}

/// 现在能不能发。返回空表示可以，否则返回该等到什么时候。
pub fn wait_until(db: &Connection, task: &Task, reserve: bool) -> Result<Option<Stamp>> {
    let now = clock::now();
    if let Some(until) = task.channel_retry_at.filter(|until| *until > now) {
        return Ok(Some(until));
    }
    if let Some(owner) = &task.owner_id {
        let sql = format!("SELECT 1 FROM telegram_users u WHERE u.id = ?1 AND {IS_ADMIN}");
        if exists(db, &sql, [owner])? {
            return Ok(None);
        }
    }
    let subject = subject(task);
    let sql = "SELECT next_allowed_at FROM forward_cooldowns WHERE subject = ?1";
    let until = find(db, sql, [&subject], |row| store::stamp(row, 0))?;
    if let Some(until) = until.filter(|until| *until > now) {
        return Ok(Some(until));
    }
    if earlier_waiting(db, task, &subject, now)? {
        return Ok(Some(now + clock::seconds(5)));
    }
    if reserve {
        db.execute(
            "INSERT INTO forward_cooldowns (subject, reserved_by, next_allowed_at) VALUES (?1, ?2, ?3)
             ON CONFLICT (subject) DO UPDATE SET reserved_by = excluded.reserved_by,
             next_allowed_at = excluded.next_allowed_at",
            params![subject, token(task), clock::text(now + clock::seconds(INTERVAL_SECONDS))],
        )?;
    }
    Ok(None)
}

fn subject(task: &Task) -> String {
    match &task.owner_id {
        Some(user) => format!("user:{user}"),
        None => format!("workspace:{}", task.workspace_id),
    }
}

/// 同一个人更早的帖子先发。正在等网络重试的除外，免得一条卡住全部。
fn earlier_waiting(db: &Connection, task: &Task, subject: &str, now: Stamp) -> Result<bool> {
    let sql = format!(
        "SELECT 1 FROM delivery_tasks t JOIN subscriptions r ON r.id = t.subscription_id
         JOIN workspaces w ON w.id = t.workspace_id JOIN telegram_channels c ON c.id = t.channel_id
         WHERE {} AND r.status = 'active' AND (c.publish_retry_at IS NULL OR c.publish_retry_at <= ?2)
         AND t.status IN ('queued', 'processing') AND t.telegram_message_id IS NULL
         AND (t.next_attempt_at IS NULL OR t.next_attempt_at <= ?2 OR t.last_error_code = 'forward_cooldown')
         AND (t.created_at, t.id) < (?3, ?4) LIMIT 1",
        same_owner()
    );
    exists(db, &sql, params![subject, clock::text(now), task.created_at, task.id])
}

/// 归还没用上的名额，并叫醒同一个人排队中的任务。
pub fn release(db: &Connection, task: &Task) -> Result<()> {
    let sql = "DELETE FROM forward_cooldowns WHERE reserved_by = ?1 RETURNING subject, next_allowed_at";
    let freed = find(db, sql, [token(task)], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?;
    let Some((subject, until)) = freed else { return Ok(()) };
    let sql = format!(
        "UPDATE delivery_tasks SET next_attempt_at = NULL, last_error_code = NULL
         WHERE status = 'queued' AND last_error_code = 'forward_cooldown' AND telegram_message_id IS NULL
         AND next_attempt_at <= ?2 AND subscription_id IN (
            SELECT r.id FROM subscriptions r JOIN workspaces w ON w.id = r.workspace_id WHERE {})",
        same_owner()
    );
    db.execute(&sql, params![subject, until])?;
    Ok(())
}

/// 记下 Telegram 要求的等待时间。只会延长，不会缩短。
pub fn hold_channel(db: &Connection, channel_id: &str, until: Stamp) -> Result<()> {
    db.execute(
        "UPDATE telegram_channels SET publish_retry_at = ?2
         WHERE id = ?1 AND (publish_retry_at IS NULL OR publish_retry_at < ?2)",
        params![channel_id, clock::text(until)],
    )?;
    Ok(())
}
