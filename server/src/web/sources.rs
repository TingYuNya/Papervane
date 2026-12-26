//! 关注的 X 账号。

use anyhow::Result;
use axum::{
    Json,
    extract::{Path, State},
    http::StatusCode,
};
use rusqlite::{Connection, Row};
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Answer, App, Body, Failure, Me, Params, Seen, Web, auth::Caller, channels::Confirmation, time};
use crate::{
    manage,
    rules::{Kind, refuse, refuse_as},
    source::{SourceError, XUser, lookup_with_timeout, parse_username},
    store::{Followed, find, list},
};

const SELECT: &str = "SELECT s.id, s.x_user_id, s.username, s.display_name, s.status, l.status,
    l.collection_issue, l.collection_issue_since, l.created_at, l.updated_at
    FROM workspace_x_sources l JOIN x_sources s ON s.id = l.x_source_id WHERE l.workspace_id = ?1";

fn describe(row: &Row) -> rusqlite::Result<Value> {
    Ok(json!({
        "id": row.get::<_, String>(0)?,
        "avatar_url": null,
        "x_user_id": row.get::<_, Option<String>>(1)?,
        "username": row.get::<_, String>(2)?,
        "display_name": row.get::<_, String>(3)?,
        "source_status": row.get::<_, String>(4)?,
        "workspace_status": row.get::<_, String>(5)?,
        "collection_issue": row.get::<_, Option<String>>(6)?,
        "collection_issue_since": time(row.get(7)?),
        "created_at": time(row.get(8)?),
        "updated_at": time(row.get(9)?),
    }))
}

fn load(db: &Connection, me: &Me, id: &str) -> Result<Value> {
    match find(db, &format!("{SELECT} AND s.id = ?2"), [&me.space, id], describe)? {
        Some(source) => Ok(source),
        None => refuse_as(Kind::Missing, "X 账号不存在或已取消关注。"),
    }
}

pub async fn all(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| {
        Ok(list(db, &format!("{SELECT} ORDER BY l.created_at, l.id"), [&me.space], describe)?.into())
    })
}

pub async fn one(State(web): App, caller: Caller, Path((space, id)): Path<(String, String)>) -> Answer {
    web.view(&caller, &space, |db, me| load(db, me, &id))
}

async fn lookup(web: &Web, user: &str, username: &str) -> Result<XUser> {
    if !web.lookups.allow(user) {
        return refuse_as(Kind::Busy, "操作太快，请稍等两秒再试。");
    }
    let (kind, message) =
        match lookup_with_timeout(web.source.as_ref(), username, std::time::Duration::from_secs(30)).await {
            Ok(user) => return Ok(user),
            Err(SourceError::NotFound) => (Kind::Invalid, "没有查到这个账号，请核对用户名，或稍后重试。"),
            Err(SourceError::Denied) => (Kind::Invalid, "这个账号受保护或已停用，无法读取公开内容。"),
            Err(SourceError::RateLimited(_)) => (Kind::Unavailable, "查询过于频繁，请稍后重试。"),
            Err(_) => (Kind::Unavailable, "暂时连不上公开采集服务，请稍后重试。"),
        };
    refuse_as(kind, message)
}

#[derive(Deserialize)]
pub struct NewSource {
    username: String,
}

pub async fn add(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Body(input): Body<NewSource>,
) -> Result<(StatusCode, Json<Value>), Failure> {
    let (user_id, username) = web.store.read(|db| {
        let me = web.enter(db, &caller, &space)?;
        me.actor().must_manage()?;
        let Some(username) = parse_username(&input.username) else {
            return refuse_as(Kind::Invalid, "请填写 X 用户名或账号主页链接，不支持帖子链接。");
        };
        if Followed::by_name(db, &me.space, &username)?.is_some_and(|known| known.status == "active") {
            return refuse("这个账号已经添加过。");
        }
        Ok((me.user.id, username))
    })?;
    let user = lookup(&web, &user_id, &username).await?;
    let source = web.change(&caller, &space, |db, me| {
        let id = manage::add_source(db, me.actor(), &username, Some(&user))?;
        load(db, me, &id)
    })?;
    Ok((StatusCode::CREATED, source))
}

pub async fn verify(State(web): App, caller: Caller, Path((space, id)): Path<(String, String)>) -> Answer {
    let (user_id, username) = web.store.read(|db| {
        let me = web.enter(db, &caller, &space)?;
        me.actor().must_manage()?;
        let source = manage::source(db, me.actor(), &id)?;
        Ok((me.user.id, source.username))
    })?;
    let user = lookup(&web, &user_id, &username).await?;
    web.change(&caller, &space, |db, me| {
        me.actor().must_manage()?;
        manage::source(db, me.actor(), &id)?;
        manage::verify_source(db, &id, &user)?;
        load(db, me, &id)
    })
}

#[derive(Deserialize)]
pub struct Toggle {
    enabled: bool,
}

pub async fn update(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Params(seen): Params<Seen>,
    Body(toggle): Body<Toggle>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        manage::set_source_enabled(db, me.actor(), &id, seen.text()?.as_deref(), toggle.enabled)?;
        load(db, me, &id)
    })
}

pub async fn unfollow(
    State(web): App,
    caller: Caller,
    Path((space, id)): Path<(String, String)>,
    Params(seen): Params<Seen>,
    Body(confirmation): Body<Confirmation>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        confirmation.check()?;
        let impact = manage::unfollow(db, me.actor(), &id, seen.text()?.as_deref())?;
        Ok(json!({
            "source_id": id,
            "removed": true,
            "paused_subscriptions": impact.paused,
            "skipped_deliveries": impact.skipped,
        }))
    })
}
