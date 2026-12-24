//! 准入与防刷。

use std::{collections::HashMap, time::Duration};

use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::time::Instant;

use crate::{
    config::JoinGate,
    store::{User, audit, exists},
    telegram::{Telegram, TelegramError},
};

const JOINED: &str = "auth.telegram.joined";

/// 验证记录与机器人、频道、群聊绑定，任何一个换了都要重新验证。算法与旧版一致。
fn scope(gate: &JoinGate, bot_id: i64) -> String {
    let digest = Sha256::digest(format!("{bot_id}/{}/{}", gate.channel_id, gate.group_id));
    digest.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// 是否已获准使用。没配置必加频道时，只有运营者和已有成员能用。
pub fn admitted(db: &Connection, user: &User, gate: Option<&JoinGate>, bot_id: i64) -> Result<bool> {
    if user.admin {
        return Ok(true);
    }
    match gate {
        Some(gate) => exists(
            db,
            "SELECT 1 FROM audit_logs WHERE actor_user_id = ?1 AND action = ?2 AND target_id = ?3",
            [user.id.as_str(), JOINED, &scope(gate, bot_id)],
        ),
        None => exists(db, "SELECT 1 FROM workspace_members WHERE user_id = ?1", [&user.id]),
    }
}

pub fn remember(db: &Connection, user: &User, gate: &JoinGate, bot_id: i64) -> Result<()> {
    audit(db, JOINED, Some(&user.id), None, ("membership_check", &scope(gate, bot_id)))
}

/// 还没加入的会话，每个给一个加入按钮。空列表表示都加入了。返回空表示暂时查不清，不放行。
pub async fn missing(telegram: &dyn Telegram, gate: &JoinGate, user_id: i64) -> Option<Vec<Value>> {
    let targets = [
        (gate.channel_id, &gate.channel_url, "📢 加入频道"),
        (gate.group_id, &gate.group_url, "💬 加入群聊"),
    ];
    let mut buttons = Vec::new();
    for (chat_id, invite, label) in targets {
        let query = json!({"chat_id": chat_id, "user_id": user_id});
        let member = telegram.call("getChatMember", query, Vec::new()).await.ok()?;
        if is_member(&member, user_id)? {
            continue;
        }
        let chat = telegram.call("getChat", json!({"chat_id": chat_id}), Vec::new()).await.ok()?;
        let url = match chat["username"].as_str() {
            Some(name) => format!("https://t.me/{name}"),
            None => invite.clone()?,
        };
        buttons.push(json!([{"text": label, "url": url}]));
    }
    Some(buttons)
}

fn is_member(member: &Value, user_id: i64) -> Option<bool> {
    if member["user"]["id"] != user_id {
        return None;
    }
    match member["status"].as_str()? {
        "creator" | "administrator" | "member" => Some(true),
        "left" | "kicked" => Some(false),
        "restricted" => member["is_member"].as_bool(),
        _ => None,
    }
}

/// 会导致频道发帖的操作前，重新确认本人和机器人都有发布权限。
pub async fn publisher(
    telegram: &dyn Telegram,
    chat_id: i64,
    user_id: i64,
    bot_id: i64,
) -> Result<(), &'static str> {
    let can_post = |member: &Value, id: i64| {
        member["user"]["id"] == id
            && (member["status"] == "creator"
                || (member["status"] == "administrator" && member["can_post_messages"] == true))
    };
    for (id, problem) in [
        (user_id, "请先确认你是该频道的所有者，或有「发布消息」权限的管理员。"),
        (bot_id, "请先把机器人设为该频道的管理员，并打开「发布消息」权限。"),
    ] {
        match telegram.call("getChatMember", json!({"chat_id": chat_id, "user_id": id}), Vec::new()).await {
            Ok(member) if can_post(&member, id) => {}
            Ok(_) | Err(TelegramError::Rejected { code: 400 | 403, .. }) => return Err(problem),
            Err(_) => return Err("暂时无法核实频道权限，请稍后重试。"),
        }
    }
    Ok(())
}

pub enum Pace {
    Normal,
    /// 刚超过上限，提醒一次。
    Warn,
    Drop,
}

/// 每人 10 秒内最多 15 次操作。
#[derive(Default)]
pub struct Limiter(HashMap<i64, (Instant, u32)>);

impl Limiter {
    const WINDOW: Duration = Duration::from_secs(10);
    const LIMIT: u32 = 15;

    pub fn check(&mut self, user_id: i64) -> Pace {
        let now = Instant::now();
        if self.0.len() > 2048 {
            self.0.retain(|_, (start, _)| now - *start < Self::WINDOW);
        }
        let (start, count) = self.0.entry(user_id).or_insert((now, 0));
        if now - *start >= Self::WINDOW {
            (*start, *count) = (now, 0);
        }
        *count += 1;
        match *count {
            ..=Self::LIMIT => Pace::Normal,
            n if n == Self::LIMIT + 1 => Pace::Warn,
            _ => Pace::Drop,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 看不懂的成员状态不放行() {
        let member = |status: &str| json!({"user": {"id": 1}, "status": status});
        assert_eq!(is_member(&member("member"), 1), Some(true));
        assert_eq!(is_member(&member("left"), 1), Some(false));
        assert_eq!(is_member(&member("restricted"), 1), None);
        assert_eq!(is_member(&member("member"), 2), None);
    }

    #[tokio::test(start_paused = true)]
    async fn 连点会被拦下并只提醒一次() {
        let mut limiter = Limiter::default();
        assert!((0..15).all(|_| matches!(limiter.check(1), Pace::Normal)));
        assert!(matches!(limiter.check(1), Pace::Warn));
        assert!(matches!(limiter.check(1), Pace::Drop));
        assert!(matches!(limiter.check(2), Pace::Normal));
        tokio::time::advance(Duration::from_secs(10)).await;
        assert!(matches!(limiter.check(1), Pace::Normal));
    }
}
