//! 转发规则与效果预览。

use anyhow::Result;
use axum::{
    Json,
    extract::{Path, State},
    http::StatusCode,
};
use rusqlite::{Connection, Row};
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Answer, App, Body, Failure, Me, Params, Seen, auth::Caller, deliveries, time};
use crate::{
    delivery::{Kind as MediaKind, Message, Payload, plan},
    manage,
    preferences::{self, Preferences},
    rules::{self, Kind, refuse, refuse_as},
    store::{Filters, StoredPost, find, list},
};

const SELECT: &str = "SELECT r.id, r.channel_id, c.title, r.x_source_id, s.username, r.include_originals,
    r.include_quotes, r.include_replies, r.include_reposts, r.include_images, r.require_image, r.require_video,
    r.status, r.created_at, r.updated_at
    FROM subscriptions r JOIN telegram_channels c ON c.id = r.channel_id AND c.workspace_id = r.workspace_id
    JOIN x_sources s ON s.id = r.x_source_id
    WHERE r.workspace_id = ?1";

fn describe(row: &Row, limited: &[String]) -> rusqlite::Result<Value> {
    let id: String = row.get(0)?;
    Ok(json!({
        "route_limited": limited.contains(&id),
        "id": id,
        "channel_id": row.get::<_, String>(1)?,
        "channel_title": row.get::<_, String>(2)?,
        "x_source_id": row.get::<_, String>(3)?,
        "x_source_username": row.get::<_, String>(4)?,
        "include_originals": row.get::<_, bool>(5)?,
        "include_quotes": row.get::<_, bool>(6)?,
        "include_replies": row.get::<_, bool>(7)?,
        "include_reposts": row.get::<_, bool>(8)?,
        "include_images": row.get::<_, bool>(9)?,
        "require_image": row.get::<_, bool>(10)?,
        "require_video": row.get::<_, bool>(11)?,
        "status": row.get::<_, String>(12)?,
        "created_at": time(row.get(13)?),
        "updated_at": time(row.get(14)?),
    }))
}

fn load(db: &Connection, me: &Me, id: &str) -> Result<Value> {
    let limited = rules::over_limit(db)?;
    match find(db, &format!("{SELECT} AND r.id = ?2"), [&me.space, id], |row| describe(row, &limited))? {
        Some(rule) => Ok(rule),
        None => refuse_as(Kind::Missing, "转发规则不存在"),
    }
}

pub async fn all(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| {
        let limited = rules::over_limit(db)?;
        let sql = format!("{SELECT} ORDER BY r.created_at, r.id");
        Ok(list(db, &sql, [&me.space], |row| describe(row, &limited))?.into())
    })
}

pub async fn one(State(web): App, caller: Caller, Path((space, id)): Path<(String, String)>) -> Answer {
    web.view(&caller, &space, |db, me| load(db, me, &id))
}

#[derive(Deserialize)]
pub struct NewRule {
    channel_id: String,
    x_source_id: String,
    #[serde(flatten)]
    changes: Changes,
}

/// 只带想改的项。没带的沿用原值，新建时沿用默认值。
#[derive(Deserialize)]
pub struct Changes {
    include_originals: Option<bool>,
    include_quotes: Option<bool>,
    include_replies: Option<bool>,
    include_reposts: Option<bool>,
    include_images: Option<bool>,
    require_image: Option<bool>,
    require_video: Option<bool>,
}

impl Changes {
    fn apply(&self, base: Filters) -> Filters {
        Filters {
            originals: self.include_originals.unwrap_or(base.originals),
            quotes: self.include_quotes.unwrap_or(base.quotes),
            replies: self.include_replies.unwrap_or(base.replies),
            reposts: self.include_reposts.unwrap_or(base.reposts),
            attach_media: self.include_images.unwrap_or(base.attach_media),
            require_image: self.require_image.unwrap_or(base.require_image),
            require_video: self.require_video.unwrap_or(base.require_video),
        }
    }
}

/// 网页新建的默认范围与旧版接口一致：原帖和引用，附带媒体。
const DEFAULTS: Filters = Filters { replies: false, reposts: false, ..Filters::everything() };

pub async fn create(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Body(input): Body<NewRule>,
) -> Result<(StatusCode, Json<Value>), Failure> {
    let rule = web.change(&caller, &space, |db, me| {
        let filters = input.changes.apply(DEFAULTS);
        let id = manage::create_rule(db, me.actor(), &input.x_source_id, &input.channel_id, &filters)?;
        load(db, me, &id)
    })?;
    Ok((StatusCode::CREATED, rule))
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum Status {
    Active,
    Paused,
}

#[derive(Deserialize)]
pub struct Update {
    status: Option<Status>,
    #[serde(flatten)]
    changes: Changes,
}

pub async fn update(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Params(seen): Params<Seen>,
    Body(update): Body<Update>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        let current = manage::rule(db, me.actor(), &id)?;
        if seen.text()?.is_some_and(|seen| seen != current.updated_at) {
            return refuse("规则已变化，请刷新后重新核对。");
        }
        let filters = update.changes.apply(current.filters);
        if filters != current.filters {
            manage::edit_rule(db, me.actor(), &id, None, &filters)?;
        }
        if let Some(status) = &update.status {
            manage::set_rule_active(db, me.actor(), &id, None, matches!(status, Status::Active))?;
        } else {
            // 什么都没改也要有管理权限，操作员只能暂停。
            me.actor().must_manage()?;
        }
        load(db, me, &id)
    })
}

pub async fn delete(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Params(seen): Params<Seen>,
) -> Result<StatusCode, Failure> {
    let _ = web.change(&caller, &space, |db, me| {
        manage::delete_rule(db, me.actor(), &id, seen.text()?.as_deref())?;
        Ok(Value::Null)
    })?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize)]
pub struct Preview {
    sample_delivery_id: String,
    #[serde(flatten)]
    rule: NewRule,
}

/// 拿一条已有的帖子，看这套设置会不会转发、发出来什么样。不会真的发送。
pub async fn preview(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Body(input): Body<Preview>,
) -> Answer {
    web.view(&caller, &space, |db, me| {
        me.actor().must_manage()?;
        let channel = manage::channel(db, me.actor(), &input.rule.channel_id)?;
        let source = manage::source(db, me.actor(), &input.rule.x_source_id)?;
        let sample = manage::task(db, me.actor(), &input.sample_delivery_id)?;
        let post = StoredPost::get(db, &sample.post_id)?.filter(|post| post.source_id == source.id);
        let Some(post) = post else {
            return refuse_as(Kind::Missing, "样本不属于当前账号，请重新选择。");
        };
        if !sample.content_visible {
            return refuse("样本的来源无法核实，请换一条帖子。");
        }
        // 样本可能来自另一个频道，只按当前空间、目标频道和账号的唯一组合查找已保存的规则。
        let sql =
            "SELECT id FROM subscriptions WHERE workspace_id = ?1 AND channel_id = ?2 AND x_source_id = ?3";
        let rule_id = find(db, sql, [&me.space, &channel.id, &source.id], |row| row.get::<_, String>(0))?;
        let prefs = match rule_id {
            Some(id) => preferences::load(db, &id)?,
            None => Preferences::default(),
        };
        let filters = input.rule.changes.apply(DEFAULTS);
        let reason =
            mismatch(&filters, &post).or_else(|| keyword_mismatch(&prefs, &post.text)).unwrap_or("matched");
        let media = if filters.attach_media { deliveries::media(&post) } else { Vec::new() };

        let sql = "SELECT coalesce(c.template_layout, w.template_layout) FROM telegram_channels c
                   JOIN workspaces w ON w.id = c.workspace_id WHERE c.id = ?1";
        let layout: String = db.query_row(sql, [&channel.id], |row| row.get(0))?;
        let author = (source.display_name.as_str(), source.username.as_str());
        let mut payload = Payload::new(&post, author, sample.post_url());
        payload.text = prefs.render(&payload.text, &source.display_name);
        payload.bot_username = web.bot_username.clone();
        payload.text_first = layout == "text_first";
        payload.media =
            media.iter().map(|item| MediaKind::from_stored(item["type"].as_str().unwrap_or(""))).collect();
        let messages: Vec<Value> = if reason == "matched" {
            plan(&payload).iter().map(|message| outline(message, &payload)).collect()
        } else {
            Vec::new()
        };
        Ok(json!({
            "matched": reason == "matched",
            "reason": reason,
            "translation_enabled": prefs.translate,
            "channel_id": channel.id,
            "template_layout": layout,
            "post_text": post.text,
            "post_url": payload.post_url,
            "media_types": payload.media.iter().map(|kind| kind.name()).collect::<Vec<_>>(),
            "media": media,
            "messages": messages,
        }))
    })
}

fn keyword_mismatch(prefs: &Preferences, text: &str) -> Option<&'static str> {
    if prefs.matches(text) {
        return None;
    }
    // 同时未命中包含词、命中排除词时，按转发规则优先说明排除原因。
    let exclusions = Preferences { exclude_words: prefs.exclude_words.clone(), ..Preferences::default() };
    Some(if exclusions.matches(text) { "keyword_required" } else { "keyword_excluded" })
}

fn mismatch(filters: &Filters, post: &StoredPost) -> Option<&'static str> {
    let types_only = Filters { require_image: false, require_video: false, ..*filters };
    if !types_only.matches(post) {
        Some("post_type_filtered")
    } else if !(Filters { require_video: false, ..*filters }).matches(post) {
        Some("image_required")
    } else if !filters.matches(post) {
        Some("video_required")
    } else {
        None
    }
}

/// 一条消息的样子：文字、附件类型、链接位置。
fn outline(message: &Message, payload: &Payload) -> Value {
    let params = &message.params;
    let (kind, body, entities) = match message.method {
        "sendMessage" => ("text", &params["text"], &params["entities"]),
        "sendPhoto" => ("photo", &params["caption"], &params["caption_entities"]),
        "sendVideo" => ("video", &params["caption"], &params["caption_entities"]),
        "sendAnimation" => ("animation", &params["caption"], &params["caption_entities"]),
        _ => ("album", &params["media"][0]["caption"], &params["media"][0]["caption_entities"]),
    };
    let entities = entities.as_array().cloned().unwrap_or_default();
    json!({
        "kind": kind,
        "text": body.as_str().unwrap_or_default(),
        "media_types": payload.media[message.media.clone()].iter().map(|kind| kind.name()).collect::<Vec<_>>(),
        "original_link": entities.iter().any(|entity| entity["url"] == payload.post_url.as_str()),
        "entities": entities,
    })
}
