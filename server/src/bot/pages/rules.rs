//! 转发规则：新建、编辑、暂停、恢复、删除。

use std::collections::HashSet;

use anyhow::Result;

use super::super::{
    Bot, Session,
    ui::{Action, Button, Draft, Only, Page, RuleChange, btn, clean, paginate, short},
};
use crate::{
    manage,
    rules::{self, refuse},
    store::{Channel, Filters, Followed, Rule},
};

const CHANGED: &str = "规则已变化，请重新打开核对。";

fn direction(username: &str, title: &str) -> String {
    format!("@{username} → {}", clean(title, 24))
}

fn describe(filters: &Filters) -> String {
    let types: Vec<_> = [
        (filters.originals, "原帖"),
        (filters.quotes, "引用"),
        (filters.replies, "回复"),
        (filters.reposts, "转帖"),
    ]
    .into_iter()
    .filter_map(|(on, label)| on.then_some(label))
    .collect();
    let must = match (filters.require_image, filters.require_video) {
        (true, true) => "，须同时有照片和视频",
        (true, false) => "，须有照片",
        (false, true) => "，须有视频",
        (false, false) => "",
    };
    let media = if filters.attach_media { "附带图片和视频" } else { "只发文字和链接" };
    format!(
        "内容　{}{must}\n附件　{media}",
        if types.is_empty() { "未选择".into() } else { types.join("、") }
    )
}

impl Bot {
    pub(super) fn rules(&self, session: &Session, page: usize, only: Option<Only>) -> Result<Page> {
        let (mut rules, limited) =
            self.store.read(|db| Ok((Rule::all(db, &session.space.id)?, rules::over_limit(db)?)))?;
        rules.retain(|rule| match &only {
            Some(Only::Source(id)) => &rule.source_id == id,
            Some(Only::Channel(id)) => &rule.channel_id == id,
            None => true,
        });
        let active = rules.iter().filter(|rule| rule.active).count();
        let mut result = Page::new(match rules.len() {
            0 => "📋 转发规则\n还没有规则。".to_owned(),
            count => format!("📋 转发规则\n运行中 {active} 条　已暂停 {} 条", count - active),
        });
        let (items, turns) = paginate(&rules, page, |page| Action::Rules { page, only: only.clone() });
        for rule in items {
            let mark = match (rule.active, limited.contains(&rule.id)) {
                (false, _) => "⏸",
                (true, true) => "⚠️",
                (true, false) => "▶️",
            };
            let label = format!("{mark} @{} → {}", rule.username, clean(&rule.channel_title, 20));
            result = result.row([btn(label, Action::Rule(rule.id.clone()))]);
        }
        result = result.row(turns);
        if session.role().manages() {
            let (source, channel) = match only {
                Some(Only::Source(id)) => (Some(id), None),
                Some(Only::Channel(id)) => (None, Some(id)),
                None => (None, None),
            };
            result = result.row([btn("➕ 新建转发", Action::NewRule { source, channel, page: 0 })]);
        }
        Ok(result)
    }

    pub(super) fn rule(&self, session: &Session, id: &str, notice: &str) -> Result<Page> {
        let (rule, limited) =
            self.store.read(|db| Ok((Rule::get(db, &session.space.id, id)?, rules::over_limit(db)?)))?;
        let Some(rule) = rule else { return refuse(CHANGED) };
        let mut text = format!(
            "{notice}{}\n状态　{}\n{}",
            direction(&rule.username, &rule.channel_title),
            if rule.active { "运行中" } else { "已暂停" },
            describe(&rule.filters)
        );
        if limited.contains(&rule.id) {
            text.push_str("\n⚠️ 超出 3 条线路名额，暂不接收新帖。");
        }
        let change = |label: &str, change| {
            btn(label, Action::ChangeRule { change, seen: Box::new(rule.clone()), confirmed: false })
        };
        let mut buttons: Vec<Button> = Vec::new();
        if rule.active && session.role().operates() {
            buttons.push(change("⏸ 暂停", RuleChange::Pause));
        }
        if session.role().manages() {
            if !rule.active {
                buttons.push(change("▶️ 恢复", RuleChange::Resume));
            }
            let draft = Draft {
                source_id: rule.source_id.clone(),
                username: rule.username.clone(),
                channel_id: rule.channel_id.clone(),
                channel_title: rule.channel_title.clone(),
                filters: rule.filters,
                original: Some(rule.clone()),
            };
            buttons.push(btn("✏️ 编辑", Action::EditRule(Box::new(draft))));
            buttons.push(change("🗑 删除", RuleChange::Delete));
        }
        let mut page = Page::new(text).row(buttons);
        if session.role().manages() {
            page = page.row([btn(
                "🔧 关键词、模板与翻译",
                Action::Preferences(super::preferences::PrefAction::Menu(id.to_owned())),
            )]);
        }
        Ok(page.row([btn("📋 规则列表", Action::Rules { page: 0, only: None })]))
    }

    /// 选账号 → 选频道 → 核对。只有一个可选时自动跳过那一步。
    pub(super) fn new_rule(
        &self,
        session: &Session,
        source: Option<String>,
        channel: Option<String>,
        page: usize,
    ) -> Result<Page> {
        session.must_manage()?;
        let space = &session.space.id;
        let (sources, channels, rules) = self
            .store
            .read(|db| Ok((Followed::all(db, space)?, Channel::all(db, space)?, Rule::all(db, space)?)))?;
        let sources: Vec<_> = sources.into_iter().filter(Followed::ready).collect();
        let channels: Vec<_> = channels.into_iter().filter(Channel::ready).collect();
        if channels.is_empty() {
            return Ok(Page::new("还没有能发帖的频道，请先绑定。").row([btn("📡 绑定频道", Action::Connect)]));
        }
        if sources.is_empty() {
            let action = Action::AddSource { channel };
            return Ok(Page::new("还没有可用的 X 账号，请先添加。").row([btn("➕ 添加 X 账号", action)]));
        }
        let used: HashSet<(&str, &str)> =
            rules.iter().map(|rule| (rule.source_id.as_str(), rule.channel_id.as_str())).collect();
        let free = |source: &Followed, target: &Channel| {
            channel.as_ref().is_none_or(|id| id == &target.id) && !used.contains(&(&source.id, &target.id))
        };

        let choices: Vec<_> = sources
            .iter()
            .filter(|item| source.as_ref().is_none_or(|id| id == &item.id))
            .filter(|item| channels.iter().any(|target| free(item, target)))
            .collect();
        let chosen = match choices[..] {
            [] => {
                return Ok(Page::new("所选账号和频道已经配对，或暂时不可用。").row([
                    btn("📋 看规则", Action::Rules { page: 0, only: None }),
                    btn("➕ 添加 X 账号", Action::AddSource { channel }),
                ]));
            }
            [single] => single,
            _ => {
                let turn = |page| Action::NewRule { source: None, channel: channel.clone(), page };
                let (items, turns) = paginate(&choices, page, turn);
                let mut result = Page::new("新建转发 · 选择 X 账号");
                for item in items {
                    let action =
                        Action::NewRule { source: Some(item.id.clone()), channel: channel.clone(), page: 0 };
                    result = result.row([btn(format!("@{}", item.username), action)]);
                }
                return Ok(result.row(turns).row([btn("➕ 添加 X 账号", Action::AddSource { channel })]));
            }
        };

        let targets: Vec<_> = channels.iter().filter(|target| free(chosen, target)).collect();
        if let [target] = targets[..] {
            let draft = Draft {
                source_id: chosen.id.clone(),
                username: chosen.username.clone(),
                channel_id: target.id.clone(),
                channel_title: target.title.clone(),
                filters: Filters::everything(),
                original: None,
            };
            return Ok(review(session, draft));
        }
        let turn = |page| Action::NewRule { source: Some(chosen.id.clone()), channel: None, page };
        let (items, turns) = paginate(&targets, page, turn);
        let mut result = Page::new(format!("@{} 转到哪个频道？", chosen.username));
        for target in items {
            let action = Action::NewRule {
                source: Some(chosen.id.clone()),
                channel: Some(target.id.clone()),
                page: 0,
            };
            // 只有重名时才带编号区分。
            let twin = targets.iter().any(|other| other.id != target.id && other.title == target.title);
            let suffix = if twin { format!(" · {}", short(&target.id)) } else { String::new() };
            result = result.row([btn(format!("{}{suffix}", clean(&target.title, 24)), action)]);
        }
        Ok(result.row(turns).row([btn("📡 绑定频道", Action::Connect)]))
    }

    pub(super) async fn save_rule(&self, session: &Session, draft: Draft) -> Result<Page> {
        session.must_manage()?;
        self.require_publisher(session, &draft.channel_id).await?;
        let actor = session.actor();
        let id = self.store.write(|db| match &draft.original {
            Some(rule) => manage::edit_rule(db, actor, &rule.id, Some(&rule.updated_at), &draft.filters)
                .map(|()| rule.id.clone()),
            None => manage::create_rule(db, actor, &draft.source_id, &draft.channel_id, &draft.filters),
        })?;
        let notice = if draft.original.is_some() {
            "✅ 已保存\n"
        } else {
            "✅ 已开始转发，之后的新帖会自动发到频道\n"
        };
        self.rule(session, &id, notice)
    }

    pub(super) async fn change_rule(
        &self,
        session: &Session,
        change: RuleChange,
        seen: Rule,
        confirmed: bool,
    ) -> Result<Page> {
        if change == RuleChange::Pause {
            session.actor().must_operate()?;
        } else {
            session.must_manage()?;
        }
        let (verb, note) = match change {
            RuleChange::Pause => ("暂停", "暂停期间的帖子不会补发。"),
            RuleChange::Resume => ("恢复", "从现在起的新帖会自动转发，之前的不补发。"),
            RuleChange::Delete => ("删除", "删除后不能撤销，已发到频道的消息会保留。"),
        };
        if !confirmed {
            let text =
                format!("{verb}这条规则？\n{}\n{note}", direction(&seen.username, &seen.channel_title));
            let back = Action::Rule(seen.id.clone());
            let action = Action::ChangeRule { change, seen: Box::new(seen), confirmed: true };
            return Ok(Page::new(text).row([btn(format!("确认{verb}"), action), btn("不了", back)]));
        }
        if change == RuleChange::Resume {
            self.require_publisher(session, &seen.channel_id).await?;
        }
        let (actor, version) = (session.actor(), Some(seen.updated_at.as_str()));
        self.store.write(|db| match change {
            RuleChange::Pause => manage::set_rule_active(db, actor, &seen.id, version, false),
            RuleChange::Resume => manage::set_rule_active(db, actor, &seen.id, version, true),
            RuleChange::Delete => manage::delete_rule(db, actor, &seen.id, version),
        })?;
        if change == RuleChange::Delete {
            let list = btn("📋 规则列表", Action::Rules { page: 0, only: None });
            return Ok(Page::new("已删除。排队中的帖子不会再发。").row([list]));
        }
        self.rule(session, &seen.id, &format!("✅ 已{verb}\n"))
    }
}

pub fn review(session: &Session, draft: Draft) -> Page {
    let mut text =
        format!("{}\n{}", direction(&draft.username, &draft.channel_title), describe(&draft.filters));
    let label = if draft.original.is_some() {
        "✅ 确认保存"
    } else {
        text.push_str("\n\n确认后立即生效，符合条件的新帖会自动公开发布。");
        if !session.user.admin {
            text.push_str("\n每 5 分钟转发一帖，其余排队。");
        }
        "✅ 确认并开始转发"
    };
    let draft = Box::new(draft);
    Page::new(text)
        .row([btn(label, Action::SaveRule(draft.clone()))])
        .row([btn("✏️ 调整内容", Action::EditRule(draft))])
}

pub fn editor(draft: Draft) -> Page {
    let filters = draft.filters;
    let with = |filters: Filters| Action::EditRule(Box::new(Draft { filters, ..draft.clone() }));
    let toggle = |on: bool, label: &str, next: Filters| {
        btn(format!("{} {label}", if on { "✅" } else { "⬜️" }), with(next))
    };
    let page = Page::new(format!(
        "{}\n点选要转发的内容，勾选「须有」表示缺了就不转。",
        direction(&draft.username, &draft.channel_title)
    ))
    .row([
        toggle(filters.originals, "原帖", Filters { originals: !filters.originals, ..filters }),
        toggle(filters.quotes, "引用", Filters { quotes: !filters.quotes, ..filters }),
    ])
    .row([
        toggle(filters.replies, "回复", Filters { replies: !filters.replies, ..filters }),
        toggle(filters.reposts, "转帖", Filters { reposts: !filters.reposts, ..filters }),
    ])
    .row([
        toggle(
            filters.require_image,
            "须有照片",
            Filters { require_image: !filters.require_image, ..filters },
        ),
        toggle(
            filters.require_video,
            "须有视频",
            Filters { require_video: !filters.require_video, ..filters },
        ),
    ])
    .row([toggle(
        filters.attach_media,
        "附带图片和视频",
        Filters { attach_media: !filters.attach_media, ..filters },
    )]);
    if filters.any_type() { page.row([btn("下一步", Action::ReviewRule(Box::new(draft)))]) } else { page }
}
