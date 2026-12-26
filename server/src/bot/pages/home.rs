//! 首页、状态与帮助。首页只突出当下该做的那一步。

use std::sync::atomic::{AtomicI64, Ordering};

use anyhow::Result;
use chrono::NaiveTime;
use rusqlite::{Connection, params};

use super::super::{
    Bot, Session,
    ui::{Action, Page, btn, clean, paginate, short},
};
use crate::{
    clock::{self, Stamp},
    store::{Channel, Followed, Rule},
};

struct Counts {
    sent: i64,
    undated: i64,
    failed: i64,
    skipped: i64,
    queued: i64,
    cooling: i64,
    processing: i64,
    uncertain: i64,
}

fn counts(db: &Connection, workspace: &str, now: Stamp) -> Result<Counts> {
    // 当前队列不受日期限制。人工确认送达时可能不知道实际发送时间，不算作今天发送。
    let start = now - clock::beijing(now).time().signed_duration_since(NaiveTime::MIN);
    let end = start + clock::seconds(86400);
    let sql = "SELECT
        count(*) FILTER (WHERE status = 'sent' AND sent_at >= ?2 AND sent_at < ?3),
        count(*) FILTER (WHERE status = 'sent' AND sent_at IS NULL),
        count(*) FILTER (WHERE status = 'failed' AND updated_at >= ?2 AND updated_at < ?3),
        count(*) FILTER (WHERE status = 'skipped' AND updated_at >= ?2 AND updated_at < ?3),
        count(*) FILTER (WHERE status = 'queued'),
        count(*) FILTER (WHERE status = 'queued' AND last_error_code = 'forward_cooldown'
                         AND next_attempt_at > ?4),
        count(*) FILTER (WHERE status = 'processing'),
        count(*) FILTER (WHERE status = 'uncertain')
        FROM delivery_tasks t WHERE t.workspace_id = ?1 AND EXISTS (
            SELECT 1 FROM telegram_channels c WHERE c.id = t.channel_id AND c.workspace_id = ?1)";
    let args = params![workspace, clock::text(start), clock::text(end), clock::text(now)];
    Ok(db.query_row(sql, args, |row| {
        Ok(Counts {
            sent: row.get(0)?,
            undated: row.get(1)?,
            failed: row.get(2)?,
            skipped: row.get(3)?,
            queued: row.get(4)?,
            cooling: row.get(5)?,
            processing: row.get(6)?,
            uncertain: row.get(7)?,
        })
    })?)
}

fn heartbeat(beat: &AtomicI64, now: Stamp, limit: u64) -> String {
    let last = beat.load(Ordering::Relaxed);
    if last == 0 {
        return "尚未收到".into();
    }
    if last < 0 || last > now.timestamp() {
        return "⚠️ 时间异常".into();
    }
    let age = now.timestamp().abs_diff(last);
    if age > limit { format!("⚠️ 已超时（{age} 秒前）") } else { format!("{age} 秒前") }
}

impl Bot {
    pub(in crate::bot) fn home(&self, session: &Session) -> Result<Page> {
        let space = &session.space;
        let (channels, sources, rules) = self.store.read(|db| {
            Ok((Channel::all(db, &space.id)?, Followed::all(db, &space.id)?, Rule::all(db, &space.id)?))
        })?;
        let mut page = Page::new("Papervane\n把 X 新帖自动转到你的频道");
        if !rules.is_empty() {
            let active = rules.iter().filter(|rule| rule.active).count();
            page.text.push_str(&format!("\n\n运行中 {active} 条　已暂停 {} 条", rules.len() - active));
        }
        if session.role().manages() {
            let new_rule = Action::NewRule { source: None, channel: None, page: 0 };
            let (hint, button) = if !channels.iter().any(Channel::ready) {
                ("第 1 步，共 3 步：绑定要接收帖子的频道。", btn("📡 绑定频道", Action::Connect))
            } else if !sources.iter().any(Followed::ready) {
                let button = if sources.is_empty() {
                    btn("➕ 添加 X 账号", Action::AddSource { channel: None })
                } else {
                    btn("🔎 检查 X 账号", Action::Sources { page: 0 })
                };
                ("第 2 步，共 3 步：添加要关注的 X 账号。", button)
            } else if rules.is_empty() {
                ("第 3 步，共 3 步：选好内容，确认后开始转发。", btn("➕ 新建转发", new_rule))
            } else {
                ("", btn("➕ 新建转发", new_rule))
            };
            if !hint.is_empty() {
                page.text.push_str(&format!("\n\n{hint}"));
            }
            page = page.row([button]);
        } else if rules.is_empty() {
            page.text.push_str("\n\n还没有转发规则，请联系空间管理员。");
        }
        if !rules.is_empty() {
            page = page.row([
                btn("📋 规则", Action::Rules { page: 0, only: None }),
                btn("📊 日志", Action::Records { status: None, trail: Vec::new() }),
            ]);
        }
        if session.spaces.len() > 1 {
            page = page.row([btn("🔄 切换空间", Action::Spaces { page: 0 })]);
        }
        Ok(page.row([btn("❓ 使用帮助", Action::Help), btn("⚙️ 设置", Action::Settings)]))
    }

    pub(super) fn status(&self, session: &Session) -> Result<Page> {
        let (channels, sources, rules, totals) = self.store.read(|db| {
            let id = &session.space.id;
            let channels = Channel::all(db, id)?;
            let sources = Followed::all(db, id)?;
            let rules = Rule::all(db, id)?;
            Ok((channels, sources, rules, counts(db, id, clock::now())?))
        })?;
        let Counts { sent, undated, failed, skipped, queued, cooling, processing, uncertain } = totals;
        let ready = channels.iter().filter(|c| c.ready()).count();
        let lost = channels.iter().filter(|c| c.status != "disabled" && !c.ready()).count();
        let enabled = sources.iter().filter(|s| s.enabled).count();
        let troubled = sources.iter().filter(|s| s.enabled && (!s.ready() || s.issue.is_some())).count();
        let active = rules.iter().filter(|r| r.active).count();
        let mut lines = vec![
            "🩺 运行状态".to_owned(),
            format!("可发布频道 {ready}　已启用 X 账号 {enabled}　启用规则 {active}"),
            "\n今日（北京时间）".to_owned(),
            format!("成功 {sent}　失败 {failed}　跳过 {skipped}"),
        ];
        if undated > 0 {
            lines.push(format!("另有 {undated} 条已送达但发送时间不详，未计入今日。"));
        }
        lines.push(format!("\n排队 {queued}（含冷却等待 {cooling}）　发送中 {processing}"));
        if cooling > 0 {
            lines.push("普通用户每 5 分钟转发一帖，间隔结束后再试。".into());
        }
        let mut page = Page::default();
        if uncertain > 0 {
            lines.push(format!("⚠️ 待核对 {uncertain} 条，请先到频道查看是否已收到。"));
            let action = Action::Records { status: Some("uncertain"), trail: Vec::new() };
            let label = if session.role().manages() { "去核对" } else { "查看待核对记录" };
            page = page.row([btn(label, action)]);
        } else {
            lines.push("待核对 0".into());
        }
        if failed > 0 {
            lines.push("⚠️ 今日有转发失败，请查看日志。".into());
        }
        if lost > 0 {
            lines.push(format!("⚠️ {lost} 个频道无发布权限"));
            page = page.row([btn("看频道", Action::Channels { page: 0 })]);
        }
        if troubled > 0 {
            lines.push(format!("⚠️ {troubled} 个 X 账号读取异常或待核实"));
        }

        // 和网页概览共用同一组进程心跳与超时口径，心跳不代表某个账号采集成功。
        let pulse = &self.store.pulse;
        let now = clock::now();
        let limit = self.poll_seconds.saturating_mul(3).saturating_add(120);
        let collector = heartbeat(&pulse.collector, now, limit);
        let worker = heartbeat(&pulse.worker, now, 300);
        lines.push(format!("\n平台最近心跳\n采集　{collector}\n投递　{worker}"));
        if session.user.admin {
            lines.push("\n平台来源健康".into());
            match &self.health {
                Some(chain) => lines.extend(chain.health_summary()),
                None => lines.push("暂无来源健康记录".into()),
            }
        }
        page.text = lines.join("\n");
        let sources = if session.role().manages() { "𝕏 来源管理" } else { "𝕏 查看来源" };
        Ok(page.row([
            btn("🔄 刷新", Action::Status),
            btn(sources, Action::Sources { page: 0 }),
            btn("📊 查看日志", Action::Records { status: None, trail: Vec::new() }),
        ]))
    }
}

pub fn spaces(session: &Session, page: usize) -> Page {
    let (items, turns) = paginate(&session.spaces, page, |page| Action::Spaces { page });
    let mut result = Page::new("选择要管理的空间");
    for space in items {
        let mark = if space.id == session.space.id { "✓ " } else { "" };
        let label =
            format!("{mark}{} · {} · {}", clean(&space.name, 20), short(&space.id), space.role.label());
        result = result.row([btn(label, Action::SwitchSpace(space.id.clone()))]);
    }
    result.row(turns)
}

pub fn help() -> Page {
    Page::new(
        "❓ 三步开始\n\
         1. 绑定频道：把机器人设为频道管理员，打开「发布消息」权限。\n\
         2. 添加账号：发送公开 X 账号的 @用户名。\n\
         3. 新建转发：选好内容并确认，之后的新帖会自动发到频道。\n\n\
         普通用户最多 3 条线路，每 5 分钟转发一帖，其余自动排队。\n\
         看到「待核对」时，请先到频道看是否已收到，再标记或重试。",
    )
}

#[cfg(test)]
mod tests {
    use std::{sync::Arc, time::Duration};

    use super::*;
    use crate::{
        demo::World,
        source::chain::{Backend, SourceChain},
        store::{Pulse, list},
        telegram::TelegramError,
    };

    #[tokio::test]
    async fn 北京零点切日且只统计未到期的普通冷却() -> Result<()> {
        let world = World::new(true, false)?;
        world.set_up().await?;
        let before = "2026-12-24 15:59:59.999999";
        let start = "2026-12-24 16:00:00.000000";
        let end = "2026-12-25 16:00:00.000000";
        let now = clock::parse("2026-12-25 02:01:00.123456").unwrap();
        let cases = [
            ("sent", Some(before), start, None, None),
            ("sent", Some(start), end, None, None),
            ("sent", Some(end), end, None, None),
            ("sent", None, start, None, None),
            ("failed", None, before, None, None),
            ("failed", None, start, None, None),
            ("skipped", None, start, None, None),
            ("skipped", None, end, None, None),
            ("queued", None, before, Some("forward_cooldown"), Some(end)),
            ("queued", None, start, Some("forward_cooldown"), Some(start)),
            ("queued", None, start, Some("telegram_429"), Some(end)),
            ("processing", None, start, None, None),
            ("uncertain", None, before, None, None),
        ];
        for _ in &cases {
            world.publish("模拟帖子", 0);
        }
        world.collector.run_once().await?;
        world.store.write(|db| {
            let space: String = db.query_row("SELECT id FROM workspaces", [], |row| row.get(0))?;
            let ids: Vec<String> = list(db, "SELECT id FROM delivery_tasks", [], |row| row.get(0))?;
            assert_eq!(ids.len(), cases.len());
            for (id, (status, sent, updated, code, due)) in ids.into_iter().zip(cases) {
                db.execute(
                    "UPDATE delivery_tasks SET status = ?2, sent_at = ?3, updated_at = ?4,
                     last_error_code = ?5, next_attempt_at = ?6 WHERE id = ?1",
                    params![id, status, sent, updated, code, due],
                )?;
            }
            let c = counts(db, &space, now)?;
            assert_eq!((c.sent, c.undated, c.failed, c.skipped), (1, 1, 1, 1));
            assert_eq!((c.queued, c.cooling, c.processing, c.uncertain), (3, 1, 1, 1));
            Ok(())
        })
    }

    fn with_health(admin: bool) -> Result<World> {
        let mut world = World::new(admin, !admin)?;
        let backend =
            Backend { name: "模拟平台来源".into(), source: world.source(), authoritative: true };
        world.bot = world.bot.with_health(Arc::new(SourceChain::new(vec![backend])), Duration::from_secs(30));
        Ok(world)
    }

    #[tokio::test]
    async fn 普通空间所有者看不到平台来源且刷新时复核权限和心跳() -> Result<()> {
        let world = with_health(false)?;
        world.set_up().await?;
        world.publish("一", 0);
        world.publish("二", 0);
        world.advance().await?;
        world.say("/status").await?;
        let (_, text, buttons) = world.screen().unwrap();
        assert!(text.contains("排队 1（含冷却等待 1）"));
        assert!(text.contains("尚未收到") && !text.contains("一切正常"));
        assert!(!text.contains("模拟平台来源"));
        assert!(buttons.iter().any(|(label, _)| label.contains("来源管理")));
        world.store.write(|db| {
            db.execute("UPDATE workspace_members SET role = 'viewer'", [])?;
            db.execute("UPDATE workspace_x_sources SET collection_issue = 'backup_source'", [])?;
            db.execute("UPDATE telegram_channels SET bot_can_post = 0", [])?;
            Ok(())
        })?;
        world.store.pulse.collector.store(clock::now().timestamp() - 240, Ordering::Relaxed);
        world.store.pulse.worker.store(clock::now().timestamp() - 301, Ordering::Relaxed);
        world.press("刷新").await?;
        let (_, text, buttons) = world.screen().unwrap();
        assert!(text.contains("采集　⚠️ 已超时") && text.contains("投递　⚠️ 已超时"));
        assert!(text.contains("无发布权限") && text.contains("读取异常"));
        assert!(!buttons.iter().any(|(label, _)| label.contains("来源管理")));
        Pulse::beat(&world.store.pulse.collector);
        Pulse::beat(&world.store.pulse.worker);
        world.press("刷新").await?;
        assert!(!world.last_reply().contains("已超时") && !world.last_reply().contains("尚未收到"));
        world.press("查看来源").await?;
        assert!(world.last_reply().contains("𝕏 账号"));
        assert_eq!(world.channel_calls().len(), 1);
        Ok(())
    }

    #[tokio::test]
    async fn 管理员能看平台来源但切换空间后不混入其他空间的待核对() -> Result<()> {
        let world = with_health(true)?;
        world.set_up().await?;
        world.publish("断线", 0);
        world.script([Some(TelegramError::Unknown { status: None })]);
        world.advance().await?;
        world.store.write(|db| {
            db.execute(
                "INSERT INTO workspaces (id, name, created_at, updated_at) VALUES ('second', '第二空间', ?1, ?1)",
                [clock::now_text()],
            )?;
            Ok(())
        })?;
        world.say("🩺 状态").await?;
        let text = world.last_reply();
        assert!(text.contains("模拟平台来源") && text.contains("待核对 1"));
        world.press("去核对").await?;
        assert!(world.last_reply().contains("转发日志 · 待核对"));
        world.say("/spaces").await?;
        world.press("第二空间").await?;
        world.press("⚙️ 设置").await?;
        assert!(world.last_reply().contains("设置"));
        world.say("/status").await?;
        let text = world.last_reply();
        assert!(text.contains("第二空间") && text.contains("待核对 0") && text.contains("可发布频道 0"));
        world.press("查看日志").await?;
        assert!(world.last_reply().contains("暂无记录"));
        assert_eq!(world.channel_calls().len(), 1);
        Ok(())
    }
}
