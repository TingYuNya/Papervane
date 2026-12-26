//! 转发记录与人工核对。

use anyhow::Result;
use axum::extract::{Path, State};
use chrono::NaiveDate;
use rusqlite::{Connection, named_params};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{Answer, App, Body, Params, auth::Caller, time, workspace};
use crate::{
    clock,
    delivery::{Task, error_text},
    manage::{self, Verdict},
    rules::{Kind, refuse, refuse_as},
    store::{StoredPost, find, list},
};

pub fn media(post: &StoredPost) -> Vec<Value> {
    let describe = |item: &crate::store::StoredMedia| {
        json!({
            "type": item.kind,
            "url": item.url,
            "preview_url": item.url.as_ref().filter(|_| item.kind == "photo"),
            "alt_text": item.alt,
            "width": item.width,
            "height": item.height,
        })
    };
    post.media.iter().map(describe).collect()
}

pub fn describe(db: &Connection, space: &str, ids: &[String]) -> Result<Vec<Value>> {
    let mut records = Vec::new();
    for id in ids {
        if let Some(task) = Task::for_workspace(db, id, space)? {
            records.push(record(db, &task)?);
        }
    }
    Ok(records)
}

/// 记录的指纹。核对时带回来，确保用户看到的就是现在这一版。
fn version(task: &Task, post: Option<&StoredPost>) -> String {
    let text = post.map_or("", |post| post.text.as_str());
    let parts = [
        task.id.as_str(),
        &task.status,
        &task.attempt.to_string(),
        &task.updated_at,
        task.reviewed_at.as_deref().unwrap_or_default(),
        task.disconnected_at.as_deref().unwrap_or_default(),
        &Value::from(task.receipts.clone()).to_string(),
        text,
    ];
    Sha256::digest(parts.join("\0")).iter().map(|byte| format!("{byte:02x}")).collect()
}

fn record(db: &Connection, task: &Task) -> Result<Value> {
    let post = StoredPost::get(db, &task.post_id)?;
    let review_version = version(task, post.as_ref());
    let blocker = manage::retry_blocker(task, post.as_ref());
    let candidate = matches!(task.status.as_str(), "failed" | "uncertain");
    let error = if task.status == "sent" && task.reviewed_at.is_some() && task.error.is_some() {
        Some("已人工确认频道完整收到，原记录曾处于待核对状态".to_owned())
    } else {
        let reason = task.error.as_deref().map(error_text);
        let parts: Vec<String> = reason.into_iter().chain(blocker.clone().filter(|_| candidate)).collect();
        (!parts.is_empty()).then(|| parts.join("。"))
    };
    // 来源说不清的旧内容不展示正文和附件。
    let post = post.filter(|_| task.content_visible);
    let has = |test: fn(&StoredPost) -> bool| post.as_ref().is_some_and(test);
    let media = post.as_ref().map(media).unwrap_or_default();
    let sql = "SELECT p.x_source_id, p.created_at, t.previous_telegram_message_id, t.enqueued_at, t.sent_at,
        t.review_action, t.reviewed_by_user_id FROM delivery_tasks t JOIN x_posts p ON p.id = t.post_id
        WHERE t.id = ?1";
    let extra = find(db, sql, [&task.id], |row| {
        Ok(json!({
            "x_source_id": row.get::<_, String>(0)?,
            "received_at": time(row.get(1)?),
            "previous_telegram_message_id": row.get::<_, Option<i64>>(2)?,
            "enqueued_at": time(row.get(3)?),
            "sent_at": time(row.get(4)?),
            "review_action": row.get::<_, Option<String>>(5)?,
            "reviewed_by_user_id": row.get::<_, Option<String>>(6)?,
        }))
    })?;
    let mut record = json!({
        "id": task.id,
        "status": task.status,
        "channel_id": task.channel_id,
        "channel_title": task.channel_title,
        "channel_username": task.channel_username,
        "x_source_username": task.source_username,
        "x_source_display_name": task.source_name,
        // 转帖的内部编号对外只显示原帖号。
        "x_post_id": task.post_x_id.rsplit(':').next(),
        "post_text": post.as_ref().map_or("旧内容的来源无法核实，已隐藏正文与附件。", |post| post.text.as_str()),
        "content_available": post.is_some(),
        "receipt_parts": if task.receipts.is_empty() { Value::Null } else { task.receipts.clone().into() },
        "x_created_at": clock::iso(task.post_created_at),
        "is_reply": has(|post| post.is_reply),
        "is_quote": has(|post| post.is_quote),
        "is_repost": has(|post| post.is_repost),
        "media_count": media.len(),
        "media": media,
        "include_images": task.attach_media,
        "attempt_count": task.attempt,
        "next_attempt_at": task.next_attempt_at.map(clock::iso),
        "last_error_code": task.error,
        "error_message": error,
        "telegram_message_id": task.message_id,
        "x_post_url": task.post_url(),
        "telegram_message_url": task.message_url(),
        "created_at": time(Some(task.created_at.clone())),
        "updated_at": time(Some(task.updated_at.clone())),
        "reviewed_at": time(task.reviewed_at.clone()),
        "review_version": review_version,
        "can_confirm_sent": task.status == "uncertain",
        "can_retry": candidate && blocker.is_none(),
    });
    if let (Some(record), Some(Value::Object(extra))) = (record.as_object_mut(), extra) {
        record.extend(extra);
    }
    Ok(record)
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Status {
    Queued,
    Processing,
    Sent,
    Failed,
    Skipped,
    Uncertain,
}

impl Status {
    fn stored(self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Processing => "processing",
            Self::Sent => "sent",
            Self::Failed => "failed",
            Self::Skipped => "skipped",
            Self::Uncertain => "uncertain",
        }
    }
}

#[derive(Deserialize)]
pub struct Search {
    status: Option<Status>,
    channel_id: Option<String>,
    source_id: Option<String>,
    delivery_id: Option<String>,
    sent_day: Option<NaiveDate>,
    #[serde(default)]
    search: String,
    cursor: Option<String>,
    limit: Option<i64>,
}

/// 按条件查一页，新的在前。多取一条用来判断后面还有没有。
fn query(db: &Connection, space: &str, search: &Search, default_limit: i64) -> Result<(Vec<String>, bool)> {
    let limit = search.limit.unwrap_or(default_limit);
    if !(1..=200).contains(&limit) || search.search.chars().count() > 200 {
        return refuse_as(Kind::Invalid, "请求格式无效");
    }
    let bounds = match search.sent_day {
        Some(day) => match workspace::day_bounds(workspace::zone(db, space)?, day) {
            Some((start, end)) => Some((clock::text(start), clock::text(end))),
            None => return refuse_as(Kind::Invalid, "日期无效"),
        },
        None => None,
    };
    let anchor: Option<String> = match &search.cursor {
        Some(id) => {
            let sql = "SELECT t.created_at FROM delivery_tasks t JOIN telegram_channels c
                ON c.id = t.channel_id AND c.workspace_id = t.workspace_id
                WHERE t.id = ?1 AND t.workspace_id = ?2";
            let Some(at) = find(db, sql, [id, space], |row| row.get(0))? else {
                return refuse_as(Kind::Missing, "分页位置不存在，请刷新列表");
            };
            Some(at)
        }
        None => None,
    };
    let sql = "SELECT t.id FROM delivery_tasks t JOIN x_posts p ON p.id = t.post_id
        JOIN x_sources s ON s.id = p.x_source_id JOIN telegram_channels c ON c.id = t.channel_id
        WHERE t.workspace_id = :space AND c.workspace_id = :space AND (:status IS NULL OR t.status = :status)
        AND (:channel IS NULL OR t.channel_id = :channel) AND (:source IS NULL OR p.x_source_id = :source)
        AND (:id IS NULL OR t.id = :id) AND (:from IS NULL OR (t.sent_at >= :from AND t.sent_at < :to))
        AND (:anchor IS NULL OR (t.created_at, t.id) < (:anchor, :cursor))
        AND (:term = '' OR instr(lower(c.title), :term) OR instr(lower(s.username), :term)
            OR instr(lower(s.display_name), :term) OR instr(p.x_post_id, :term)
            OR (t.content_verified AND p.content_verified AND t.variant_id IS NULL
                AND instr(lower(p.text), :term)))
        ORDER BY t.created_at DESC, t.id DESC LIMIT :limit";
    let args = named_params! {
        ":space": space,
        ":status": search.status.map(Status::stored),
        ":channel": search.channel_id,
        ":source": search.source_id,
        ":id": search.delivery_id,
        ":from": bounds.as_ref().map(|range| &range.0),
        ":to": bounds.as_ref().map(|range| &range.1),
        ":anchor": anchor,
        ":cursor": search.cursor,
        ":term": search.search.trim().to_ascii_lowercase(),
        ":limit": limit + 1,
    };
    let mut ids: Vec<String> = list(db, sql, args, |row| row.get(0))?;
    let more = ids.len() as i64 > limit;
    ids.truncate(limit as usize);
    Ok((ids, more))
}

pub async fn recent(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Params(search): Params<Search>,
) -> Answer {
    web.view(&caller, &space, |db, me| {
        Ok(describe(db, &me.space, &query(db, &me.space, &search, 100)?.0)?.into())
    })
}

pub async fn page(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Params(search): Params<Search>,
) -> Answer {
    web.view(&caller, &space, |db, me| {
        let (ids, more) = query(db, &me.space, &search, 50)?;
        Ok(json!({"items": describe(db, &me.space, &ids)?, "next_cursor": ids.last().filter(|_| more)}))
    })
}

pub async fn one(State(web): App, caller: Caller, Path((space, id)): Path<(String, String)>) -> Answer {
    web.view(&caller, &space, |db, me| record(db, &manage::task(db, me.actor(), &id)?))
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    ConfirmSent,
    Retry,
}

#[derive(Deserialize)]
pub struct Review {
    action: Action,
    #[serde(default)]
    confirm_original_not_sent: bool,
    expected_review_version: Option<String>,
}

pub async fn review(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Body(review): Body<Review>,
) -> Answer {
    let answer = web.change(&caller, &space, |db, me| {
        let task = manage::task(db, me.actor(), &id)?;
        let post = StoredPost::get(db, &task.post_id)?;
        let current = match &review.expected_review_version {
            Some(seen) => *seen == version(&task, post.as_ref()),
            // 没带指纹的旧页面只能做第一次决定。
            None => task.reviewed_at.is_none(),
        };
        if !current {
            return refuse("投递记录已变化，请刷新并重新核对频道中的消息。");
        }
        let verdict = match review.action {
            Action::ConfirmSent => Verdict::Sent,
            Action::Retry if !review.confirm_original_not_sent => {
                return refuse_as(Kind::Invalid, "必须确认原消息未发送，避免重复投递。");
            }
            Action::Retry => Verdict::Retry,
        };
        manage::review(db, me.actor(), &id, None, verdict)?;
        record(db, &manage::task(db, me.actor(), &id)?)
    })?;
    web.store.work.notify_one();
    Ok(answer)
}
