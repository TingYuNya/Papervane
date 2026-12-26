//! 转发规则：筛选哪些帖子，以及每人最多几条线路。

use anyhow::Result;
use rusqlite::{Connection, params};

use crate::{
    clock,
    store::{Filters, IS_ADMIN, StoredPost, User, find, list},
};

/// 普通用户跨空间合计的线路上限。暂停也占名额。
pub const ROUTE_LIMIT: i64 = 3;
const SWAP_SECONDS: i64 = 300;

/// 线路算在创建者名下。没有创建者的老规则算在个人空间主人名下。要求规则别名 `r`、空间别名 `w`。
pub const OWNER: &str = "coalesce(r.created_by_user_id, w.personal_owner_user_id)";

// 和规则列表、采集计划使用同一归属条件。暂停仍计数，错连其他空间频道的旧行不占名额。
const ROUTES: &str = "FROM subscriptions r JOIN workspaces w ON w.id = r.workspace_id
    JOIN telegram_channels c ON c.id = r.channel_id AND c.workspace_id = r.workspace_id";

impl Filters {
    pub const fn everything() -> Self {
        Self {
            originals: true,
            quotes: true,
            replies: true,
            reposts: true,
            require_image: false,
            require_video: false,
            attach_media: true,
        }
    }

    pub fn any_type(&self) -> bool {
        self.originals || self.quotes || self.replies || self.reposts
    }

    /// 一条帖子可能既是回复又带引用。按「转帖、回复、引用、原帖」的次序归入第一种。
    pub fn matches(&self, post: &StoredPost) -> bool {
        let has = |kind: &str| post.media.iter().any(|media| media.kind == kind);
        if (self.require_image && !has("photo")) || (self.require_video && !has("video")) {
            return false;
        }
        if post.is_repost {
            self.reposts
        } else if post.is_reply {
            self.replies
        } else if post.is_quote {
            self.quotes
        } else {
            self.originals
        }
    }
}

/// 超出名额的规则编号。每人保留最早的 3 条，其余暂不接收新帖。平台管理员不限。
pub fn over_limit(db: &Connection) -> Result<Vec<String>> {
    let sql = format!(
        "SELECT ranked.id FROM (
            SELECT r.id, row_number() OVER (PARTITION BY {OWNER} ORDER BY r.created_at, r.id) AS place, {OWNER} AS owner
            {ROUTES}
         ) ranked LEFT JOIN telegram_users u ON u.id = ranked.owner
         WHERE place > ?1 AND owner IS NOT NULL AND (u.id IS NULL OR NOT {IS_ADMIN})"
    );
    list(db, &sql, [ROUTE_LIMIT], |row| row.get(0))
}

fn count(db: &Connection, user_id: &str) -> Result<i64> {
    let sql = format!("SELECT count(*) {ROUTES} WHERE {OWNER} = ?1");
    Ok(db.query_row(&sql, [user_id], |row| row.get(0))?)
}

fn slot(user_id: &str) -> String {
    format!("routes:{user_id}")
}

/// 新建规则前占名额。首次填满不用等，删掉再建算「换绑」，两次换绑至少隔 5 分钟。
pub fn reserve(db: &Connection, user: &User) -> Result<()> {
    if user.admin {
        return Ok(());
    }
    let used = count(db, &user.id)?;
    if used >= ROUTE_LIMIT {
        return refuse("最多绑定 3 条线路，暂停仍占名额。请先删除一条规则，或联系平台管理员。");
    }
    let sql = "SELECT reserved_by, next_allowed_at FROM forward_cooldowns WHERE subject = ?1";
    let state = find(db, sql, [slot(&user.id)], |row| {
        Ok((row.get::<_, String>(0)?.parse::<i64>().unwrap_or(0), crate::store::stamp(row, 1)?))
    })?;
    // 没有记录说明从未删过规则，不受换绑间隔限制。
    let Some((peak, allowed_at)) = state else { return Ok(()) };
    let now = clock::now();
    let mut next = allowed_at;
    if used < peak {
        let wait = (allowed_at - now).num_seconds() + 1;
        if allowed_at > now {
            return refuse(&format!("每 5 分钟可换绑一次，请等 {wait} 秒再试。"));
        }
        next = now + clock::seconds(SWAP_SECONDS);
    }
    db.execute(
        "UPDATE forward_cooldowns SET reserved_by = ?2, next_allowed_at = ?3 WHERE subject = ?1",
        params![slot(&user.id), peak.max(used + 1).to_string(), clock::text(next)],
    )?;
    Ok(())
}

/// 删除规则前登记，名额算回创建者，哪怕是队友删的。
pub fn release(db: &Connection, rule_id: &str) -> Result<()> {
    let sql = format!(
        "SELECT u.id {ROUTES}
         JOIN telegram_users u ON u.id = {OWNER} WHERE r.id = ?1 AND NOT {IS_ADMIN}"
    );
    let Some(owner) = find(db, &sql, [rule_id], |row| row.get::<_, String>(0))? else { return Ok(()) };
    db.execute(
        "INSERT INTO forward_cooldowns (subject, reserved_by, next_allowed_at) VALUES (?1, ?2, ?3)
         ON CONFLICT (subject) DO UPDATE SET
         reserved_by = max(CAST(reserved_by AS INTEGER), CAST(excluded.reserved_by AS INTEGER))",
        params![slot(&owner), count(db, &owner)?.to_string(), clock::now_text()],
    )?;
    Ok(())
}

/// 拒绝的性质。网页据此选状态码，机器人只显示文字。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// 没登录或登录过期。
    Unknown,
    Denied,
    Missing,
    /// 状态已变或条件不满足。
    Conflict,
    Invalid,
    /// 操作太频繁。
    Busy,
    /// 外部服务暂时不可用。
    Unavailable,
}

/// 可以原样告诉用户的拒绝原因。其他错误只显示通用提示，细节不外传。
#[derive(Debug)]
pub struct Refused(pub String, pub Kind);

impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Refused {}

pub fn refuse<T>(message: &str) -> Result<T> {
    refuse_as(Kind::Conflict, message)
}

pub fn refuse_as<T>(kind: Kind, message: &str) -> Result<T> {
    Err(Refused(message.to_owned(), kind).into())
}
