//! X 账号与频道。

use anyhow::Result;

use super::super::{
    Bot, Session,
    ui::{Action, Only, Page, btn, clean, paginate},
};
use crate::{
    clock,
    manage::{self, Impact},
    rules::refuse,
    source::{SourceError, lookup_with_timeout, parse_username},
    store::{Channel, Followed, find},
};

const CHANGED: &str = "资料已变化，请重新打开核对。";

fn source_state(source: &Followed) -> &'static str {
    match (source.status.as_str(), source.enabled) {
        ("pending_verification", _) => "核实中",
        ("active", false) => "已停用",
        ("active", true) if source.issue.is_some() => "读取异常",
        ("active", true) => "正常",
        ("disabled", _) => "平台停用",
        _ => "账号无效",
    }
}

fn channel_state(channel: &Channel) -> &'static str {
    match channel.status.as_str() {
        "active" if channel.can_post => "可发布",
        "disabled" => "已解绑",
        _ => "无发布权限",
    }
}

fn channel_name(channel: &Channel) -> String {
    let link = channel.username.as_ref().map_or_else(String::new, |name| format!(" · @{name}"));
    format!("{}{link}", clean(&channel.title, 24))
}

impl Bot {
    pub(super) fn sources(&self, session: &Session, page: usize) -> Result<Page> {
        let sources = self.store.read(|db| Followed::all(db, &session.space.id))?;
        let (items, turns) = paginate(&sources, page, |page| Action::Sources { page });
        let mut result = Page::new(match sources.len() {
            0 => "𝕏 账号\n还没有关注任何账号。".to_owned(),
            count => format!("𝕏 账号 · {count} 个"),
        });
        for source in items {
            let label = format!("@{} · {}", source.username, source_state(source));
            result = result.row([btn(label, Action::Source(source.id.clone()))]);
        }
        result = result.row(turns);
        if session.role().manages() {
            result = result.row([btn("➕ 添加 X 账号", Action::AddSource { channel: None })]);
        }
        Ok(result)
    }

    pub(super) fn add_source(&self, session: &Session, channel: Option<String>) -> Result<Page> {
        session.must_manage()?;
        Ok(Page::new("请发送公开 X 账号的 @用户名，或主页链接。").ask(Action::EnterSource { channel }))
    }

    pub(super) fn enter_source(
        &self,
        session: &Session,
        channel: Option<String>,
        text: &str,
    ) -> Result<Page> {
        session.must_manage()?;
        let Some(username) = parse_username(text) else {
            let text = "没认出用户名。请发送 @用户名 或主页链接，不要发帖子链接。";
            return Ok(Page::new(text).ask(Action::EnterSource { channel }));
        };
        if let Some(known) = self.store.read(|db| Followed::by_name(db, &session.space.id, &username))? {
            if known.ready() {
                return self.new_rule(session, Some(known.id), channel, 0);
            }
            return self.source(session, &known.id, "这个账号已经添加过。\n");
        }
        let text = format!("添加 @{username}？");
        Ok(Page::new(text).row([btn("✅ 确认添加", Action::CreateSource { username, channel })]))
    }

    pub(super) async fn create_source(
        &self,
        session: &Session,
        username: &str,
        channel: Option<String>,
    ) -> Result<Page> {
        session.must_manage()?;
        // 私聊和其他用户共用轮询。超出短预算就先记为待核实，让后台继续查询。
        let verified = match lookup_with_timeout(
            self.source.as_ref(),
            username,
            std::time::Duration::from_secs(8),
        )
        .await
        {
            Ok(user) => Some(user),
            Err(SourceError::NotFound) => {
                return refuse(
                    "没有查到这个账号，请检查拼写。确认无误的话，可能是查询服务暂时出错，请稍后再试。",
                );
            }
            Err(SourceError::Denied) => return refuse("这个账号受保护或已停用，无法读取公开内容。"),
            // 暂时查不到先存下，采集时会自动补核实。
            Err(_) => None,
        };
        let add = |db: &_| manage::add_source(db, session.actor(), username, verified.as_ref());
        let id = self.store.write(|db| add(db))?;
        match verified {
            Some(_) => self.new_rule(session, Some(id), channel, 0),
            None => self.source(session, &id, "已添加。X 暂时连不上，稍后会自动核实。\n"),
        }
    }

    pub(super) fn source(&self, session: &Session, id: &str, notice: &str) -> Result<Page> {
        let Some(source) = self.store.read(|db| Followed::get(db, &session.space.id, id))? else {
            return refuse(CHANGED);
        };
        let mut text = format!(
            "{notice}@{} · {}\n状态　{}",
            source.username,
            clean(&source.display_name, 40),
            source_state(&source)
        );
        let issue = match source.issue.as_deref() {
            Some("history_gap") => "来源只给了部分历史，中间可能缺帖。",
            Some("backfill") => "正在补读较早的帖子。",
            Some("rate_limited") => "来源限制访问频率，稍后自动再试。",
            Some("backup_source") => "主来源出故障，正用备用来源，可能有遗漏，恢复后会补上。",
            Some("account_missing") => "多次核对都查不到这个账号，可能已改名或注销。",
            Some("account_denied") => "这个账号受保护或已停用，读不到新帖。",
            Some("storage_error") => "有内容没能保存，请运营者检查磁盘空间。",
            Some(_) => "暂时读不到帖子，稍后自动再试。",
            None => "",
        };
        if !issue.is_empty() {
            text.push_str(&format!("\n{issue}"));
        }
        let mut page = Page::new(text);
        let only = Some(Only::Source(source.id.clone()));
        let rules = btn("📋 相关规则", Action::Rules { page: 0, only });
        if !session.role().manages() {
            return Ok(page.row([rules]));
        }
        if source.ready() {
            let action = Action::NewRule { source: Some(source.id.clone()), channel: None, page: 0 };
            page = page.row([btn("➕ 新建转发", action)]);
        }
        let (id, seen) = (source.id.clone(), source.updated_at.clone());
        let toggle = Action::ToggleSource { id: id.clone(), seen: seen.clone(), confirmed: false };
        Ok(page.row([rules]).row([
            btn(if source.enabled { "停用" } else { "启用" }, toggle),
            btn("取消关注", Action::Unfollow { id, seen, confirmed: false }),
        ]))
    }

    pub(super) fn toggle_source(
        &self,
        session: &Session,
        id: String,
        seen: String,
        confirmed: bool,
    ) -> Result<Page> {
        session.must_manage()?;
        let source = self.current_source(session, &id, &seen)?;
        let (verb, note) = if source.enabled {
            ("停用", "相关规则会暂停，之后需手动恢复。")
        } else {
            ("启用", "之前暂停的规则需手动恢复。")
        };
        if !confirmed {
            let action = Action::ToggleSource { id: id.clone(), seen, confirmed: true };
            return Ok(Page::new(format!("{verb} @{}？\n{note}", source.username))
                .row([btn(format!("确认{verb}"), action), btn("不了", Action::Source(id))]));
        }
        self.store
            .write(|db| manage::set_source_enabled(db, session.actor(), &id, Some(&seen), !source.enabled))?;
        self.source(session, &id, &format!("已{verb}。\n"))
    }

    pub(super) fn unfollow(
        &self,
        session: &Session,
        id: String,
        seen: String,
        confirmed: bool,
    ) -> Result<Page> {
        session.must_manage()?;
        let source = self.current_source(session, &id, &seen)?;
        if !confirmed {
            let text =
                format!("取消关注 @{}？\n相关规则会暂停，排队中的帖子不再发送，日志保留。", source.username);
            let action = Action::Unfollow { id: id.clone(), seen, confirmed: true };
            return Ok(Page::new(text).row([btn("确认取消关注", action), btn("不了", Action::Source(id))]));
        }
        let impact = self.store.write(|db| manage::unfollow(db, session.actor(), &id, Some(&seen)))?;
        let text = format!("已取消关注 @{}。\n{}", source.username, describe(impact));
        Ok(Page::new(text).row([btn("𝕏 账号列表", Action::Sources { page: 0 })]))
    }

    fn current_source(&self, session: &Session, id: &str, seen: &str) -> Result<Followed> {
        match self.store.read(|db| Followed::get(db, &session.space.id, id))? {
            Some(source) if source.updated_at == seen => Ok(source),
            _ => refuse(CHANGED),
        }
    }

    pub(super) fn channels(&self, session: &Session, page: usize) -> Result<Page> {
        let channels = self.store.read(|db| Channel::all(db, &session.space.id))?;
        let (items, turns) = paginate(&channels, page, |page| Action::Channels { page });
        let mut result = Page::new(match channels.len() {
            0 => "📡 频道\n还没有绑定频道。".to_owned(),
            count => format!("📡 频道 · {count} 个"),
        });
        for channel in items {
            let label = format!("{} · {}", clean(&channel.title, 24), channel_state(channel));
            result = result.row([btn(label, Action::Channel(channel.id.clone()))]);
        }
        result = result.row(turns);
        if session.role().manages() {
            result = result.row([btn("📡 绑定频道", Action::Connect)]);
        }
        Ok(result)
    }

    pub(super) fn channel(&self, session: &Session, id: &str) -> Result<Page> {
        let (channel, last) = self.store.read(|db| {
            let sql = "SELECT max(sent_at) FROM delivery_tasks
                WHERE channel_id = ?1 AND workspace_id = ?2 AND status = 'sent'";
            let last: Option<String> = find(db, sql, [id, &session.space.id], |row| row.get(0))?.flatten();
            Ok((Channel::get(db, &session.space.id, id)?, last))
        })?;
        let Some(channel) = channel else { return refuse(CHANGED) };
        let last = last.as_deref().and_then(clock::parse).map_or("暂无".to_owned(), clock::beijing_minute);
        let text = format!("{}\n状态　{}\n最近发送　{last}", channel_name(&channel), channel_state(&channel));
        let mut page = Page::new(text);
        let only = Some(Only::Channel(channel.id.clone()));
        let rules = btn("📋 相关规则", Action::Rules { page: 0, only });
        if !session.role().manages() {
            return Ok(page.row([rules]));
        }
        if channel.ready() {
            let action = Action::NewRule { source: None, channel: Some(channel.id.clone()), page: 0 };
            page = page.row([btn("➕ 新建转发", action)]);
        } else {
            page = page.row([btn("📡 重新绑定", Action::Connect)]);
        }
        page = page.row([rules]);
        if channel.status != "disabled" {
            let action = Action::Disconnect { id: channel.id, seen: channel.updated_at, confirmed: false };
            page = page.row([btn("解除绑定", action)]);
        }
        Ok(page)
    }

    pub(super) fn disconnect_page(
        &self,
        session: &Session,
        id: String,
        seen: String,
        confirmed: bool,
    ) -> Result<Page> {
        if !confirmed {
            let text = "解除绑定这个频道？\n相关规则会暂停，排队中的帖子不再发送，日志保留。";
            let action = Action::Disconnect { id: id.clone(), seen, confirmed: true };
            return Ok(Page::new(text).row([btn("确认解除", action), btn("不了", Action::Channel(id))]));
        }
        let impact = self.store.write(|db| manage::disconnect(db, session.actor(), &id, Some(&seen)))?;
        let text = format!("已解除绑定。\n{}", describe(impact));
        Ok(Page::new(text).row([btn("📡 频道列表", Action::Channels { page: 0 })]))
    }
}

fn describe(impact: Impact) -> String {
    format!("暂停 {} 条规则，取消 {} 条排队。", impact.paused, impact.skipped)
}
