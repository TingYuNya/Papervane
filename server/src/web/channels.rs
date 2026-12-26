//! 频道。绑定要在 Telegram 里选频道，网页只给出机器人入口。

use anyhow::Result;
use axum::extract::{Path, State};
use rusqlite::{Connection, Row, params};
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Answer, App, Body, Me, Params, Seen, auth::Caller, deliveries, time, workspace};
use crate::{
    clock, manage,
    rules::{Kind, refuse, refuse_as},
    store::{self, audit, exists, find, list},
};

/// 一次查齐频道资料、规则数、最近发送和连续失败次数。
const SELECT: &str = "SELECT c.id, c.telegram_chat_id, c.username, c.title, c.timezone, c.template_layout,
    c.alert_recipient_user_ids, c.disconnected_at, c.bot_can_post, c.status, c.last_permission_checked_at,
    c.permission_lost_at, c.created_at, c.updated_at,
    (SELECT count(*) FROM subscriptions r WHERE r.channel_id = c.id AND r.workspace_id = c.workspace_id),
    (SELECT max(sent_at) FROM delivery_tasks t WHERE t.channel_id = c.id
        AND t.workspace_id = c.workspace_id AND t.status = 'sent'),
    (SELECT count(*) FROM delivery_tasks t WHERE t.channel_id = c.id
        AND t.workspace_id = c.workspace_id AND t.status = 'failed'
        AND t.updated_at > coalesce((SELECT max(o.updated_at) FROM delivery_tasks o
            WHERE o.channel_id = c.id AND o.workspace_id = c.workspace_id AND o.status IN ('sent', 'uncertain')), ''))
    FROM telegram_channels c WHERE c.workspace_id = ?1";

fn describe(row: &Row) -> rusqlite::Result<Value> {
    Ok(json!({
        "id": row.get::<_, String>(0)?,
        "telegram_chat_id": row.get::<_, i64>(1)?,
        "username": row.get::<_, Option<String>>(2)?,
        "title": row.get::<_, String>(3)?,
        "timezone": row.get::<_, String>(4)?,
        "template_layout": row.get::<_, Option<String>>(5)?,
        "alert_recipient_user_ids": store::json::<Value>(row.get(6)?),
        "disconnected_at": time(row.get(7)?),
        "bot_can_post": row.get::<_, bool>(8)?,
        "status": row.get::<_, String>(9)?,
        "last_permission_checked_at": time(row.get(10)?),
        "permission_lost_at": time(row.get(11)?),
        "created_at": time(row.get(12)?),
        "updated_at": time(row.get(13)?),
        "subscription_count": row.get::<_, i64>(14)?,
        "last_sent_at": time(row.get(15)?),
        "consecutive_failures": row.get::<_, i64>(16)?,
        "avatar_url": null,
    }))
}

fn load(db: &Connection, me: &Me, id: &str) -> Result<Value> {
    match find(db, &format!("{SELECT} AND c.id = ?2"), [&me.space, id], describe)? {
        Some(channel) => Ok(channel),
        None => refuse_as(Kind::Missing, "频道不存在"),
    }
}

/// 本人是否验证过自己是这个频道的管理员。权限丢失或解绑后仍可处理善后。
fn can_manage(db: &Connection, me: &Me, id: &str) -> Result<bool> {
    let sql = "SELECT 1 FROM channel_authorizations a JOIN telegram_channels c ON c.id = a.channel_id
         WHERE c.id = ?1 AND c.workspace_id = ?2 AND a.telegram_user_id = ?3
         AND a.telegram_role IN ('creator', 'administrator')
         AND (a.verification_status = 'verified' OR c.status IN ('permission_lost', 'disabled'))";
    Ok(me.role.manages() && exists(db, sql, [id, &me.space, &me.user.id])?)
}

fn must_manage(db: &Connection, me: &Me, id: &str) -> Result<()> {
    me.actor().must_manage()?;
    if can_manage(db, me, id)? {
        return Ok(());
    }
    refuse_as(Kind::Denied, "请先通过 Bot 验证你在该频道的管理员身份")
}

pub async fn connection(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |_, _| Ok(json!({"bot_url": workspace::bot_url(&web)})))
}

pub async fn all(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| {
        Ok(list(db, &format!("{SELECT} ORDER BY c.created_at, c.id"), [&me.space], describe)?.into())
    })
}

pub async fn one(State(web): App, caller: Caller, Path((space, id)): Path<(String, String)>) -> Answer {
    web.view(&caller, &space, |db, me| load(db, me, &id))
}

/// 可以接收频道告警的人：验证过的频道管理员。
fn recipients(db: &Connection, id: &str) -> Result<Vec<Value>> {
    let sql = "SELECT u.id, u.first_name, u.username FROM channel_authorizations a
         JOIN telegram_users u ON u.id = a.telegram_user_id
         WHERE a.channel_id = ?1 AND a.verification_status = 'verified' AND u.telegram_id > 0 ORDER BY u.id";
    list(db, sql, [id], |row| {
        Ok(json!({
            "user_id": row.get::<_, String>(0)?,
            "first_name": row.get::<_, String>(1)?,
            "username": row.get::<_, Option<String>>(2)?,
        }))
    })
}

pub async fn details(State(web): App, caller: Caller, Path((space, id)): Path<(String, String)>) -> Answer {
    web.view(&caller, &space, |db, me| {
        let channel = load(db, me, &id)?;
        let manages = can_manage(db, me, &id)?;
        let sql = "SELECT id FROM delivery_tasks WHERE channel_id = ?1 AND workspace_id = ?2
            ORDER BY created_at DESC, id DESC LIMIT 5";
        let recent: Vec<String> = list(db, sql, [&id, &me.space], |row| row.get(0))?;
        let sql = "SELECT count(*) FROM subscriptions WHERE channel_id = ?1 AND workspace_id = ?2 AND status = 'active'";
        let active: i64 = db.query_row(sql, [&id, &me.space], |row| row.get(0))?;
        Ok(json!({
            "can_manage": manages,
            "can_remove": false,
            "subscription_count": channel["subscription_count"],
            "active_subscription_count": active,
            "last_sent_at": channel["last_sent_at"],
            "consecutive_failures": channel["consecutive_failures"],
            "recent_deliveries": deliveries::describe(db, &me.space, &recent)?,
            "alert_recipient_options": if manages { recipients(db, &id)? } else { Vec::new() },
            "channel": channel,
        }))
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Update {
    title: Option<String>,
    timezone: Option<String>,
    /// 外层空表示没传，内层空表示跟随空间设置。
    #[serde(default, deserialize_with = "given")]
    template_layout: Option<Option<workspace::Layout>>,
    #[serde(default, deserialize_with = "given")]
    alert_recipient_user_ids: Option<Option<Vec<String>>>,
}

fn given<'de, T: Deserialize<'de>, D: serde::Deserializer<'de>>(value: D) -> Result<Option<T>, D::Error> {
    T::deserialize(value).map(Some)
}

pub async fn update(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Params(seen): Params<Seen>,
    Body(update): Body<Update>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        let current = manage::channel(db, me.actor(), &id)?;
        must_manage(db, me, &id)?;
        if seen.text()?.is_some_and(|seen| seen != current.updated_at) {
            return refuse("频道已变化，请刷新后重新核对。");
        }
        let title = update.title.as_deref().map(str::trim);
        if title.is_some_and(|title| title.is_empty() || title.chars().count() > 255) {
            return refuse_as(Kind::Invalid, "频道名称需在 1 到 255 个字之间。");
        }
        if let Some(zone) = &update.timezone {
            workspace::valid_zone(zone)?;
        }
        if let Some(Some(chosen)) = &update.alert_recipient_user_ids {
            let options = recipients(db, &id)?;
            let known = |user: &String| options.iter().any(|option| option["user_id"] == user.as_str());
            let mut unique = chosen.clone();
            unique.sort();
            unique.dedup();
            if unique.len() != chosen.len() || !chosen.iter().all(known) {
                return refuse_as(Kind::Invalid, "通知接收人必须是已验证的频道管理员，且不能重复。");
            }
        }
        db.execute(
            "UPDATE telegram_channels SET title = coalesce(?2, title), timezone = coalesce(?3, timezone),
                template_layout = CASE WHEN ?4 THEN ?5 ELSE template_layout END,
                alert_recipient_user_ids = CASE WHEN ?6 THEN ?7 ELSE alert_recipient_user_ids END,
                updated_at = ?8 WHERE id = ?1",
            params![
                id,
                title,
                update.timezone,
                update.template_layout.is_some(),
                update.template_layout.flatten().map(workspace::Layout::stored),
                update.alert_recipient_user_ids.is_some(),
                update.alert_recipient_user_ids.flatten().map(|ids| json!(ids).to_string()),
                clock::now_text(),
            ],
        )?;
        audit(db, "channel.update", Some(&me.user.id), Some(&me.space), ("telegram_channel", &id))?;
        load(db, me, &id)
    })
}

/// 影响较大的操作要求明确确认。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Confirmation {
    confirmed: bool,
}

impl Confirmation {
    pub fn check(&self) -> Result<()> {
        if self.confirmed { Ok(()) } else { refuse_as(Kind::Invalid, "请先确认这次操作。") }
    }
}

pub async fn disconnect(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Params(seen): Params<Seen>,
    Body(confirmation): Body<Confirmation>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        confirmation.check()?;
        manage::channel(db, me.actor(), &id)?;
        must_manage(db, me, &id)?;
        let impact = manage::disconnect(db, me.actor(), &id, seen.text()?.as_deref())?;
        Ok(json!({
            "channel": load(db, me, &id)?,
            "paused_subscriptions": impact.paused,
            "skipped_deliveries": impact.skipped,
        }))
    })
}
