//! 日常管理操作。机器人私聊和网页都调用这里，两边规则因此始终一致。
//!
//! 约定：每个函数都在调用方的一次事务里执行。`seen` 是用户看到那一页时的 `updated_at`，
//! 传了就要求记录没被别人改过。

use anyhow::Result;
use rusqlite::{Connection, params};

use crate::{
    clock,
    collector::apply_user,
    delivery::{Task, error_text},
    rules::{self, Kind, refuse, refuse_as},
    source::XUser,
    store::{Channel, Filters, Followed, Role, Rule, StoredPost, User, audit, exists, new_id},
};

const CHANGED: &str = "记录已变化，请刷新后重新核对。";

/// 谁在哪个空间操作。
#[derive(Clone, Copy)]
pub struct Actor<'a> {
    pub user: &'a User,
    pub space: &'a str,
    pub role: Role,
}

impl Actor<'_> {
    /// 只在写入事务内使用。查找 X 账号和核对频道权限期间，授权可能已过期或被撤销。
    fn require_current(&self, db: &Connection) -> Result<()> {
        let current = crate::store::user_by_telegram(db, self.user.telegram_id)?
            .filter(|u| u.id == self.user.id && u.admin == self.user.admin);
        if let Some(user) = current
            && crate::store::workspaces(db, &user)?
                .iter()
                .any(|space| space.id == self.space && space.role == self.role)
        {
            return Ok(());
        }
        refuse_as(Kind::Denied, "原空间的权限已变化，操作已取消。请重新打开主菜单。")
    }

    pub fn must_manage(&self) -> Result<()> {
        if self.role.manages() {
            return Ok(());
        }
        refuse_as(Kind::Denied, "只有空间所有者或管理员可以操作。")
    }

    pub fn must_operate(&self) -> Result<()> {
        if self.role.operates() {
            return Ok(());
        }
        refuse_as(Kind::Denied, "你在这个空间只有查看权限。")
    }

    fn log(&self, db: &Connection, action: &str, kind: &str, id: &str) -> Result<()> {
        audit(db, action, Some(&self.user.id), Some(self.space), (kind, id))
    }
}

/// 连带影响：暂停了几条规则，取消了几条排队。
#[derive(Clone, Copy, Debug)]
pub struct Impact {
    pub paused: usize,
    pub skipped: usize,
}

fn unchanged(current: &str, seen: Option<&str>) -> Result<()> {
    if seen.is_none_or(|seen| seen == current) { Ok(()) } else { refuse(CHANGED) }
}

fn missing<T>(value: Option<T>, message: &str) -> Result<T> {
    value.map_or_else(|| refuse_as(Kind::Missing, message), Ok)
}

pub fn source(db: &Connection, actor: Actor, id: &str) -> Result<Followed> {
    missing(Followed::get(db, actor.space, id)?, "X 账号不存在或已取消关注。")
}

pub fn channel(db: &Connection, actor: Actor, id: &str) -> Result<Channel> {
    missing(Channel::get(db, actor.space, id)?, "频道不存在。")
}

pub fn rule(db: &Connection, actor: Actor, id: &str) -> Result<Rule> {
    missing(Rule::get(db, actor.space, id)?, "转发规则不存在。")
}

pub fn task(db: &Connection, actor: Actor, id: &str) -> Result<Task> {
    missing(Task::for_workspace(db, id, actor.space)?, "投递记录不存在。")
}

/// 关注一个账号。`verified` 为空表示暂时没核实，采集时会自动补上。返回账号编号。
pub fn add_source(db: &Connection, actor: Actor, username: &str, verified: Option<&XUser>) -> Result<String> {
    actor.require_current(db)?;
    actor.must_manage()?;
    let now = clock::now_text();
    db.execute(
        "INSERT INTO x_sources (id, username, display_name, created_at, updated_at)
         VALUES (?1, ?2, ?2, ?3, ?3) ON CONFLICT (username) DO NOTHING",
        params![new_id(), username, now],
    )?;
    let id: String =
        db.query_row("SELECT id FROM x_sources WHERE username = ?1", [username], |row| row.get(0))?;
    if let Some(user) = verified {
        verify_source(db, &id, user)?;
    }
    db.execute(
        "INSERT INTO workspace_x_sources (id, workspace_id, x_source_id, created_by_user_id, created_at,
            updated_at) VALUES (?1, ?2, ?3, ?4, ?5, ?5) ON CONFLICT (workspace_id, x_source_id) DO NOTHING",
        params![new_id(), actor.space, id, actor.user.id, now],
    )?;
    actor.log(db, "x_source.create", "x_source", &id)?;
    Ok(id)
}

pub fn verify_source(db: &Connection, id: &str, user: &XUser) -> Result<()> {
    if apply_user(db, id, user).is_err() {
        return refuse("这个用户名现在属于另一个 X 账号，或已被平台停用，请联系运营者。");
    }
    Ok(())
}

/// 停用时连带暂停规则。启用不会自动恢复规则。
pub fn set_source_enabled(
    db: &Connection,
    actor: Actor,
    id: &str,
    seen: Option<&str>,
    enabled: bool,
) -> Result<()> {
    actor.require_current(db)?;
    actor.must_manage()?;
    unchanged(&source(db, actor, id)?.updated_at, seen)?;
    db.execute(
        "UPDATE workspace_x_sources SET status = ?3, updated_at = ?4, last_seen_post_id = NULL
         WHERE workspace_id = ?1 AND x_source_id = ?2",
        params![actor.space, id, if enabled { "enabled" } else { "disabled" }, clock::now_text()],
    )?;
    if !enabled {
        pause_rules(db, actor, "x_source_id", id)?;
    }
    actor.log(db, "x_source.update", "x_source", id)
}

pub fn unfollow(db: &Connection, actor: Actor, id: &str, seen: Option<&str>) -> Result<Impact> {
    actor.require_current(db)?;
    actor.must_manage()?;
    unchanged(&source(db, actor, id)?.updated_at, seen)?;
    db.execute(
        "DELETE FROM workspace_x_sources WHERE workspace_id = ?1 AND x_source_id = ?2",
        [actor.space, id],
    )?;
    let paused = pause_rules(db, actor, "x_source_id", id)?;
    let skipped = db.execute(
        "UPDATE delivery_tasks SET status = 'skipped', last_error_code = 'source_unfollowed',
         next_attempt_at = NULL, updated_at = ?3 WHERE workspace_id = ?1 AND status = 'queued'
         AND post_id IN (SELECT id FROM x_posts WHERE x_source_id = ?2)",
        params![actor.space, id, clock::now_text()],
    )?;
    actor.log(db, "x_source.unfollow", "x_source", id)?;
    Ok(Impact { paused, skipped })
}

pub fn disconnect(db: &Connection, actor: Actor, id: &str, seen: Option<&str>) -> Result<Impact> {
    actor.require_current(db)?;
    actor.must_manage()?;
    let channel = channel(db, actor, id)?;
    unchanged(&channel.updated_at, seen)?;
    let now = clock::now_text();
    if channel.status != "disabled" {
        db.execute(
            "UPDATE telegram_channels SET status = 'disabled', bot_can_post = 0, disconnected_at = ?2,
             updated_at = ?2 WHERE id = ?1",
            [id, &now],
        )?;
        db.execute(
            "UPDATE channel_authorizations SET verification_status = 'permission_lost', last_checked_at = ?2
             WHERE channel_id = ?1",
            [id, &now],
        )?;
        actor.log(db, "channel.disconnect", "telegram_channel", id)?;
    }
    let paused = pause_rules(db, actor, "channel_id", id)?;
    let skipped = db.execute(
        "UPDATE delivery_tasks SET status = 'skipped', last_error_code = 'channel_disconnected',
         next_attempt_at = NULL, updated_at = ?2 WHERE channel_id = ?1 AND status = 'queued'",
        [id, &now],
    )?;
    Ok(Impact { paused, skipped })
}

/// `column` 只会是代码里写死的列名。
fn pause_rules(db: &Connection, actor: Actor, column: &str, id: &str) -> Result<usize> {
    let sql = format!(
        "UPDATE subscriptions SET status = 'paused', updated_at = ?3
         WHERE workspace_id = ?1 AND {column} = ?2 AND status = 'active'"
    );
    Ok(db.execute(&sql, [actor.space, id, &clock::now_text()])?)
}

fn ensure_ready(db: &Connection, actor: Actor, source_id: &str, channel_id: &str) -> Result<()> {
    if !channel(db, actor, channel_id)?.ready() {
        return refuse("频道没有发布权限，请先重新绑定。");
    }
    if !source(db, actor, source_id)?.ready() {
        return refuse("X 账号尚未核实或已停用，请先检查账号。");
    }
    Ok(())
}

fn ensure_types(filters: &Filters) -> Result<()> {
    if filters.any_type() { Ok(()) } else { refuse_as(Kind::Invalid, "至少要选一种帖子类型。") }
}

/// 新建并立即运行。
pub fn create_rule(
    db: &Connection,
    actor: Actor,
    source_id: &str,
    channel_id: &str,
    filters: &Filters,
) -> Result<String> {
    actor.require_current(db)?;
    actor.must_manage()?;
    ensure_types(filters)?;
    ensure_ready(db, actor, source_id, channel_id)?;
    let pair = "SELECT 1 FROM subscriptions WHERE channel_id = ?1 AND x_source_id = ?2";
    if exists(db, pair, [channel_id, source_id])? {
        return refuse("这个账号和频道已经有规则了。");
    }
    rules::reserve(db, actor.user)?;
    let id = new_id();
    db.execute(
        "INSERT INTO subscriptions (id, workspace_id, created_by_user_id, channel_id, x_source_id,
            include_originals, include_quotes, include_replies, include_reposts, require_image,
            require_video, include_images, status, activated_at, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, 'active', ?13, ?13, ?13)",
        params![
            id,
            actor.space,
            actor.user.id,
            channel_id,
            source_id,
            filters.originals,
            filters.quotes,
            filters.replies,
            filters.reposts,
            filters.require_image,
            filters.require_video,
            filters.attach_media,
            clock::now_text(),
        ],
    )?;
    actor.log(db, "subscription.create_active", "subscription", &id)?;
    Ok(id)
}

/// 改内容不改变从何时开始转发，也不改变运行状态。
pub fn edit_rule(
    db: &Connection,
    actor: Actor,
    id: &str,
    seen: Option<&str>,
    filters: &Filters,
) -> Result<()> {
    actor.require_current(db)?;
    actor.must_manage()?;
    ensure_types(filters)?;
    unchanged(&rule(db, actor, id)?.updated_at, seen)?;
    db.execute(
        "UPDATE subscriptions SET activated_at = coalesce(activated_at, updated_at),
            include_originals = ?2, include_quotes = ?3, include_replies = ?4, include_reposts = ?5,
            require_image = ?6, require_video = ?7, include_images = ?8, updated_at = ?9 WHERE id = ?1",
        params![
            id,
            filters.originals,
            filters.quotes,
            filters.replies,
            filters.reposts,
            filters.require_image,
            filters.require_video,
            filters.attach_media,
            clock::now_text(),
        ],
    )?;
    actor.log(db, "subscription.update", "subscription", id)
}

/// 恢复后只转发从现在起的新帖。
pub fn set_rule_active(
    db: &Connection,
    actor: Actor,
    id: &str,
    seen: Option<&str>,
    active: bool,
) -> Result<()> {
    actor.require_current(db)?;
    if active {
        actor.must_manage()?;
    } else {
        actor.must_operate()?;
    }
    let rule = rule(db, actor, id)?;
    unchanged(&rule.updated_at, seen)?;
    if active {
        ensure_ready(db, actor, &rule.source_id, &rule.channel_id)?;
    }
    if rule.active == active {
        return Ok(());
    }
    db.execute(
        "UPDATE subscriptions SET status = ?2, activated_at = CASE WHEN ?3 THEN ?4 ELSE activated_at END,
         updated_at = ?4 WHERE id = ?1",
        params![id, if active { "active" } else { "paused" }, active, clock::now_text()],
    )?;
    actor.log(db, "subscription.update", "subscription", id)
}

pub fn delete_rule(db: &Connection, actor: Actor, id: &str, seen: Option<&str>) -> Result<()> {
    actor.require_current(db)?;
    actor.must_manage()?;
    unchanged(&rule(db, actor, id)?.updated_at, seen)?;
    rules::release(db, id)?;
    // 任务的 updated_at 是投递员的凭据，这里不动它，正在发送的回执才能照常落盘。
    db.execute("UPDATE delivery_tasks SET subscription_id = NULL WHERE subscription_id = ?1", [id])?;
    db.execute("DELETE FROM subscriptions WHERE id = ?1", [id])?;
    actor.log(db, "subscription.delete", "subscription", id)
}

/// 人工核对的结论。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    /// 频道里已经完整收到。
    Sent,
    /// 频道里一条都没有，重新发送。
    Retry,
}

/// 这条投递不能重发的原因。空表示可以。
pub fn retry_blocker(task: &Task, post: Option<&StoredPost>) -> Option<String> {
    if !matches!(task.status.as_str(), "failed" | "uncertain") {
        return Some("当前状态不能重新发送。".into());
    }
    if task.invalid_receipts {
        return Some("为避免重复，已禁止重试。".into());
    }
    if task.has_evidence() {
        return Some("已收到过发送回执，重试会造成重复。缺少的部分请手动补发。".into());
    }
    match post.map(|post| task.eligibility(post)) {
        Some(Ok(())) => None,
        Some(Err(code)) => Some(format!("暂时不能重试：{}。", error_text(code))),
        None => Some(CHANGED.into()),
    }
}

pub fn may_retry(role: Role, task: &Task) -> bool {
    if task.status == "uncertain" { role.manages() } else { role.operates() }
}

pub fn review(db: &Connection, actor: Actor, id: &str, seen: Option<&str>, verdict: Verdict) -> Result<()> {
    actor.require_current(db)?;
    let task = task(db, actor, id)?;
    let now = clock::now_text();
    let action = match verdict {
        Verdict::Sent => {
            actor.must_manage()?;
            unchanged(&task.updated_at, seen)?;
            if task.status != "uncertain" {
                return refuse("只有待核对的投递可以标记为已收到。");
            }
            db.execute(
                "UPDATE delivery_tasks SET status = 'sent', review_action = 'confirm_sent',
                 reviewed_by_user_id = ?2, reviewed_at = ?3, next_attempt_at = NULL, updated_at = ?3
                 WHERE id = ?1",
                params![id, actor.user.id, now],
            )?;
            "delivery.confirm_sent"
        }
        Verdict::Retry => {
            actor.must_operate()?;
            if !may_retry(actor.role, &task) {
                actor.must_manage()?;
            }
            unchanged(&task.updated_at, seen)?;
            let post = StoredPost::get(db, &task.post_id)?;
            if let Some(reason) = retry_blocker(&task, post.as_ref()) {
                return refuse(&reason);
            }
            db.execute(
                "UPDATE delivery_tasks SET status = 'queued', attempt_count = 0, next_attempt_at = NULL,
                 last_error_code = NULL, review_action = 'retry', reviewed_by_user_id = ?2, reviewed_at = ?3,
                 updated_at = ?3 WHERE id = ?1",
                params![id, actor.user.id, now],
            )?;
            "delivery.retry_requested"
        }
    };
    actor.log(db, action, "delivery_task", id)
}
