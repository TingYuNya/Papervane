//! 空间、概览与系统状态。

use std::sync::atomic::{AtomicI64, Ordering};

use anyhow::Result;
use axum::{
    Json,
    extract::{Path, State},
};
use chrono::{Days, NaiveDate, NaiveTime, TimeZone, Utc};
use chrono_tz::Tz;
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Answer, App, Body, Failure, Web, auth, auth::Caller, deliveries};
use crate::{
    clock::{self, Stamp},
    rules::{Kind, refuse_as},
    store::{self, Role, User, audit, workspaces},
};

fn role_name(role: Role) -> &'static str {
    match role {
        Role::Owner => "owner",
        Role::Admin => "admin",
        Role::Operator => "operator",
        Role::Viewer => "viewer",
    }
}

fn zone_name(db: &Connection, space: &str) -> Result<String> {
    Ok(db.query_row("SELECT timezone FROM workspaces WHERE id = ?1", [space], |row| row.get(0))?)
}

pub fn list(db: &Connection, user: &User) -> Result<Vec<Value>> {
    let describe = |space: store::Workspace| {
        let zone = zone_name(db, &space.id)?;
        Ok(json!({"id": space.id, "name": space.name, "role": role_name(space.role), "timezone": zone}))
    };
    workspaces(db, user)?.into_iter().map(describe).collect()
}

pub async fn all(State(web): App, caller: Caller) -> Answer {
    Ok(Json(web.store.read(|db| Ok(list(db, &auth::current_user(db, &caller)?)?.into()))?))
}

pub async fn show(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| {
        let found = list(db, &me.user)?.into_iter().find(|item| item["id"] == me.space.as_str());
        Ok(found.unwrap_or_default())
    })
}

pub fn bot_url(web: &Web) -> String {
    format!("https://t.me/{}", web.bot_username)
}

pub async fn ready(State(web): App) -> Answer {
    web.store.read(|db| Ok(db.query_row("SELECT 1", [], |_| Ok(()))?))?;
    Ok(Json(json!({"status": "ready", "service": "api", "checks": {"database": "ready"}})))
}

pub async fn system(State(web): App) -> Result<Json<Value>, Failure> {
    Ok(Json(json!({
        "service": "api",
        "status": "available",
        "mode": "authenticated_dashboard",
        "external_delivery": "available",
        "x_collector_provider": "fxtwitter",
        "x_credentials_required": false,
        "bot_url": bot_url(&web),
    })))
}

/// 某一天在该时区的起止时刻。遇到夏令时跳过零点的日子，取当天最早的有效时刻。
pub fn day_bounds(zone: Tz, day: NaiveDate) -> Option<(Stamp, Stamp)> {
    let start = |day: NaiveDate| {
        let midnight = day.and_time(NaiveTime::MIN);
        let hours = (0..4).map(|hour| midnight + clock::seconds(hour * 3600));
        let mut found = hours.filter_map(|at| zone.from_local_datetime(&at).earliest());
        found.next().map(|at| at.with_timezone(&Utc))
    };
    Some((start(day)?, start(day.checked_add_days(Days::new(1))?)?))
}

pub fn zone(db: &Connection, space: &str) -> Result<Tz> {
    Ok(zone_name(db, space)?.parse().unwrap_or(chrono_tz::Asia::Shanghai))
}

fn vitality(beat: &AtomicI64, limit: i64, alive: &'static str) -> &'static str {
    match beat.load(Ordering::Relaxed) {
        0 => "never_observed",
        at if clock::now().timestamp() - at <= limit => alive,
        _ => "stale",
    }
}

pub async fn overview(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| {
        let zone = zone(db, &me.space)?;
        let day = clock::now().with_timezone(&zone).date_naive();
        let Some((start, end)) = day_bounds(zone, day) else {
            return refuse_as(Kind::Invalid, "时区无效");
        };
        let mut counts =
            json!({"queued": 0, "processing": 0, "sent": 0, "failed": 0, "skipped": 0, "uncertain": 0});
        let visible = "FROM delivery_tasks t WHERE t.workspace_id = ?1 AND EXISTS (
            SELECT 1 FROM telegram_channels c WHERE c.id = t.channel_id AND c.workspace_id = ?1)";
        let sql = format!("SELECT status, count(*) {visible} GROUP BY status");
        let rows: Vec<(String, i64)> =
            store::list(db, &sql, [&me.space], |row| Ok((row.get(0)?, row.get(1)?)))?;
        for (status, count) in rows {
            counts[status] = count.into();
        }
        let sql = format!(
            "SELECT count(*) FILTER (WHERE sent_at >= ?2 AND sent_at < ?3),
            count(*) FILTER (WHERE sent_at IS NULL) {visible} AND status = 'sent'"
        );
        let (today, undated): (i64, i64) =
            db.query_row(&sql, params![me.space, clock::text(start), clock::text(end)], |row| {
                Ok((row.get(0)?, row.get(1)?))
            })?;
        let pick = |filter: &str| -> Result<Vec<Value>> {
            let sql = format!("SELECT id {visible} {filter} LIMIT 5");
            let ids: Vec<String> = store::list(db, &sql, [&me.space], |row| row.get(0))?;
            deliveries::describe(db, &me.space, &ids)
        };
        let pulse = &web.store.pulse;
        Ok(json!({
            "timezone": zone.name(),
            "day": day.to_string(),
            "day_start": clock::iso(start),
            "day_end": clock::iso(end),
            "sent_today": today,
            "sent_without_time": undated,
            "delivery_counts": counts,
            "recent_deliveries": pick("ORDER BY created_at DESC, id DESC")?,
            "attention_deliveries":
                pick("AND status IN ('failed', 'uncertain') ORDER BY updated_at DESC, id DESC")?,
            "services": {
                "scope": "shared_platform_processes",
                "observed_at": clock::iso(clock::now()),
                "collector": vitality(&pulse.collector, web.poll_seconds * 3 + 120, "polling"),
                // 单条投递最长 3 分钟，期间不会跳动。
                "worker": vitality(&pulse.worker, 300, "fresh"),
            },
        }))
    })
}

fn read_settings(db: &Connection, space: &str) -> Result<Value> {
    Ok(db.query_row("SELECT name, timezone FROM workspaces WHERE id = ?1", [space], |row| {
        Ok(json!({"name": row.get::<_, String>(0)?, "timezone": row.get::<_, String>(1)?}))
    })?)
}

pub async fn settings(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| read_settings(db, &me.space))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    name: Option<String>,
    timezone: Option<String>,
}

pub fn valid_zone(name: &str) -> Result<()> {
    if name.parse::<Tz>().is_ok() { Ok(()) } else { refuse_as(Kind::Invalid, "时区无效") }
}

pub async fn save_settings(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Body(settings): Body<Settings>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        if me.role != Role::Owner {
            return refuse_as(Kind::Denied, "只有空间所有者可以修改空间设置。");
        }
        let name = settings.name.as_deref().map(str::trim);
        if name.is_some_and(|name| name.is_empty() || name.chars().count() > 120) {
            return refuse_as(Kind::Invalid, "空间名称需在 1 到 120 个字之间。");
        }
        if let Some(zone) = &settings.timezone {
            valid_zone(zone)?;
        }
        db.execute(
            "UPDATE workspaces SET name = coalesce(?2, name), timezone = coalesce(?3, timezone), updated_at = ?4
             WHERE id = ?1",
            params![me.space, name, settings.timezone, clock::now_text()],
        )?;
        audit(db, "workspace.update", Some(&me.user.id), Some(&me.space), ("workspace", &me.space))?;
        read_settings(db, &me.space)
    })
}

/// 图文排列方式：自动，或正文优先。
#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Layout {
    Auto,
    TextFirst,
}

impl Layout {
    pub fn stored(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::TextFirst => "text_first",
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Template {
    layout: Layout,
}

pub async fn template(State(web): App, caller: Caller, Path(space): Path<String>) -> Answer {
    web.view(&caller, &space, |db, me| {
        let sql = "SELECT template_layout FROM workspaces WHERE id = ?1";
        let layout: String = db.query_row(sql, [&me.space], |row| row.get(0))?;
        Ok(json!({"layout": layout}))
    })
}

pub async fn save_template(
    State(web): App,
    caller: Caller,
    Path(space): Path<String>,
    Body(template): Body<Template>,
) -> Answer {
    web.change(&caller, &space, |db, me| {
        me.actor().must_manage()?;
        let layout = template.layout.stored();
        db.execute(
            "UPDATE workspaces SET template_layout = ?2, updated_at = ?3 WHERE id = ?1",
            [me.space.as_str(), layout, &clock::now_text()],
        )?;
        audit(db, "template.update", Some(&me.user.id), Some(&me.space), ("workspace", &me.space))?;
        Ok(json!({"layout": layout}))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 一天的起止按当地时区算() {
        let day = NaiveDate::from_ymd_opt(2026, 12, 24).unwrap();
        let (start, end) = day_bounds(chrono_tz::Asia::Shanghai, day).unwrap();
        assert_eq!(clock::iso(start), "2026-12-23T16:00:00Z");
        assert_eq!((end - start).num_hours(), 24);
        // 圣地亚哥在这天零点拨快一小时，当天只有 23 小时。
        let day = NaiveDate::from_ymd_opt(2024, 9, 8).unwrap();
        let (start, end) = day_bounds(chrono_tz::America::Santiago, day).unwrap();
        assert_eq!((end - start).num_hours(), 23);
    }
}
