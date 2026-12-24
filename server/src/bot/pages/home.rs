//! 首页、状态与帮助。首页只突出当下该做的那一步。

use anyhow::Result;
use rusqlite::Connection;

use super::super::{
    Bot, Session,
    ui::{Action, Page, btn, clean, paginate, short},
};
use crate::store::{Channel, Followed, Rule};

fn count(db: &Connection, sql: &str, workspace: &str) -> Result<i64> {
    Ok(db.query_row(sql, [workspace], |row| row.get(0))?)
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
        Ok(page.row([btn("❓ 使用帮助", Action::Help)]))
    }

    pub(super) fn status(&self, session: &Session) -> Result<Page> {
        self.store.read(|db| {
            let id = &session.space.id;
            let channels = Channel::all(db, id)?;
            let sources = Followed::all(db, id)?;
            let rules = Rule::all(db, id)?;
            let tasks = |filter: &str| {
                count(
                    db,
                    &format!("SELECT count(*) FROM delivery_tasks WHERE workspace_id = ?1 AND {filter}"),
                    id,
                )
            };
            let queued = tasks("status = 'queued'")?;
            let uncertain = tasks("status = 'uncertain'")?;
            let day = "updated_at > strftime('%Y-%m-%d %H:%M:%f000', 'now', '-1 day')";
            let sent = tasks(&format!("status = 'sent' AND {day}"))?;
            let failed = tasks(&format!("status = 'failed' AND {day}"))?;

            let lost = channels.iter().filter(|c| c.status == "permission_lost").count();
            let troubled =
                sources.iter().filter(|s| s.enabled && (s.status != "active" || s.issue.is_some())).count();
            let mut lines = vec![
                "🩺 运行状态".to_owned(),
                format!("频道 {} 个可发布", channels.iter().filter(|c| c.ready()).count()),
                format!("X 账号 {} 个可用", sources.iter().filter(|s| s.ready()).count()),
                format!("规则 {} 条运行中", rules.iter().filter(|r| r.active).count()),
                format!("近 24 小时 成功 {sent}　失败 {failed}　排队 {queued}"),
            ];
            let mut page = Page::default();
            if uncertain > 0 {
                lines.push(format!("\n⚠️ {uncertain} 条待核对，请到频道查看是否已收到"));
                let action = Action::Records { status: Some("uncertain"), trail: Vec::new() };
                page = page.row([btn("去核对", action)]);
            }
            if lost > 0 {
                lines.push(format!("⚠️ {lost} 个频道丢失发布权限"));
                page = page.row([btn("看频道", Action::Channels { page: 0 })]);
            }
            if troubled > 0 {
                lines.push(format!("⚠️ {troubled} 个 X 账号读取异常"));
                page = page.row([btn("看账号", Action::Sources { page: 0 })]);
            }
            if uncertain == 0 && lost == 0 && troubled == 0 {
                lines.push("\n✅ 一切正常".to_owned());
            }
            page.text = lines.join("\n");
            Ok(page)
        })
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
