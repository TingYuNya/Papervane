//! 私聊试发。浏览日志、查看预览、核对结果都不发送频道消息。

use std::time::Duration;

use anyhow::Result;

use super::super::{
    Bot, Session,
    ui::{Action, Button, Page, btn, clean, paginate},
};
use crate::{
    clock::beijing_minute,
    delivery::{
        Worker, error_text,
        trial::{self, Entry},
    },
    rules::refuse,
};

#[derive(Clone, Debug)]
pub(crate) enum TrialAction {
    Preview(String),
    Targets(String, usize),
    Select { sample: String, channel: String },
    History(usize),
    View(String, usize),
    Confirm(String),
    Send(String),
    Review { id: String, sent: bool, confirmed: bool },
}

fn button(text: impl Into<String>, action: TrialAction) -> Button {
    btn(text, Action::Trial(action))
}

fn history_button() -> Button {
    button("我的试发记录", TrialAction::History(0))
}

fn state(status: &str) -> &'static str {
    match status {
        "prepared" => "预览",
        "expired" => "已过期",
        "sending" => "发送中",
        "sent" => "已发送",
        "failed" => "未发出",
        _ => "待核对",
    }
}

fn destination(entry: &Entry) -> String {
    format!("「{}」({})", clean(&entry.title, 36), entry.chat_id)
}

impl Bot {
    pub(in crate::bot) async fn trial_page(
        &self,
        session: &Session,
        action: TrialAction,
        _text: Option<&str>,
    ) -> Result<Page> {
        use TrialAction::*;
        session.must_manage()?;
        let Some(worker) = &self.trial_worker else { return refuse("试发暂未启用。") };
        let actor = session.actor();
        let load = |id: &str| self.store.read(|db| trial::lookup(db, actor, id));
        match action {
            Preview(sample) => self.trial_targets(session, sample, 0),
            Targets(sample, page) => self.trial_targets(session, sample, page),
            History(page) => self.trial_history(session, page),
            Select { sample, channel } => {
                self.trial_publisher(session, &channel).await?;
                let id = worker.prepare_trial(actor, &sample, &channel)?;
                show(worker, session, load(&id)?, 0, false)
            }
            View(id, page) => show(worker, session, load(&id)?, page, false),
            Confirm(id) => show(worker, session, load(&id)?, 0, true),
            Send(id) => {
                let entry = load(&id)?;
                if entry.status == "prepared" {
                    self.trial_publisher(session, &entry.channel).await?;
                    worker.send_trial(actor, &id).await?;
                }
                show(worker, session, load(&id)?, 0, false)
            }
            Review { id, sent, confirmed } => {
                let entry = load(&id)?;
                if entry.status != "uncertain" || (!sent && entry.evidence) {
                    return refuse("记录已变化，请重新打开试发记录核对。");
                }
                if !confirmed {
                    let verdict = if sent { "已完整收到" } else { "一条都没收到" };
                    let text = format!(
                        "确认频道{}{}？\n只记录核对结果，不会重新发送。",
                        destination(&entry),
                        verdict
                    );
                    let next = Review { id: id.clone(), sent, confirmed: true };
                    return Ok(Page::new(text)
                        .row([button(format!("确认{verdict}"), next)])
                        .row([button("再核对一下", View(id, 0))]));
                }
                self.trial_publisher(session, &entry.channel).await?;
                self.store.write(|db| trial::review(db, actor, &id, sent))?;
                self.store.work.notify_one();
                show(worker, session, load(&id)?, 0, false)
            }
        }
    }

    async fn trial_publisher(&self, session: &Session, channel: &str) -> Result<()> {
        match tokio::time::timeout(Duration::from_secs(8), self.require_publisher(session, channel)).await {
            Ok(result) => result,
            Err(_) => refuse("频道权限核验超时，本次操作已取消。请稍后重试。"),
        }
    }

    fn trial_targets(&self, session: &Session, sample: String, index: usize) -> Result<Page> {
        let channels = self.store.read(|db| trial::targets(db, session.actor(), &sample))?;
        let mut page = Page::new("选择试发频道。先在私聊预览，确认后才会发到频道。");
        if channels.is_empty() {
            page.text.push_str("\n没有可用频道，请先绑定你有发布权限的频道。");
        }
        let (items, turns) =
            paginate(&channels, index, |n| Action::Trial(TrialAction::Targets(sample.clone(), n)));
        for (id, title, chat) in items {
            let action = TrialAction::Select { sample: sample.clone(), channel: id.clone() };
            page = page.row([button(format!("{} · {chat}", clean(title, 24)), action)]);
        }
        Ok(page.row(turns).row([history_button(), btn("返回日志详情", Action::Record(sample))]))
    }

    fn trial_history(&self, session: &Session, index: usize) -> Result<Page> {
        let rows = self.store.read(|db| trial::history(db, session.actor(), index))?;
        let mut page = Page::new("我的试发记录 · 北京时间");
        if rows.is_empty() {
            page.text.push_str("\n暂无记录。");
        }
        let more = rows.len() > trial::PAGE_SIZE;
        for row in rows.into_iter().take(trial::PAGE_SIZE) {
            let time = beijing_minute(row.created);
            let label = format!("{} · {} · {}", state(&row.status), &time[5..], clean(&row.title, 18));
            page = page.row([button(label, TrialAction::View(row.id, 0))]);
        }
        let mut turns = Vec::new();
        if index > 0 {
            turns.push(button("上一页", TrialAction::History(index - 1)));
        }
        if more {
            turns.push(button("下一页", TrialAction::History(index + 1)));
        }
        Ok(page.row(turns).row([btn("返回转发日志", Action::Records { status: None, trail: Vec::new() })]))
    }
}

fn show(worker: &Worker, session: &Session, entry: Entry, index: usize, confirm: bool) -> Result<Page> {
    use TrialAction::*;
    let id = entry.id.clone();
    let target = destination(&entry);
    if entry.status == "prepared" {
        let preview = worker.preview_trial(session.actor(), &entry)?;
        let mut text = format!(
            "试发至{target} · 预计 {} 段\n仅用原文和已有附件，不翻译、不截图。附件不可用时可能只发文字。",
            preview.messages
        );
        if preview.already_sent {
            text.push_str("\n⚠️ 这条帖子已正式发到该频道，试发会再发布一次。");
        }
        if confirm {
            text.push_str("\n\n确认向该频道真实发送？频道成员可见。");
            return Ok(Page::new(text)
                .row([button("确认向该频道真实发送", Send(id.clone()))])
                .row([button("取消，返回预览", View(id, 0))]));
        }
        let Some(body) = preview.pages.get(index) else {
            return refuse("预览已变化，请重新打开。");
        };
        let count = preview.pages.len();
        let expiry = beijing_minute(entry.expires);
        text.push_str(&format!("\n预览 {}/{count} · {expiry} 前有效（北京时间）\n\n{body}", index + 1));
        let mut turns = Vec::new();
        if index > 0 {
            turns.push(button("上一页", View(id.clone(), index - 1)));
        }
        if index + 1 < count {
            turns.push(button("下一页", View(id.clone(), index + 1)));
        }
        return Ok(Page::new(text)
            .row(turns)
            .row([button("核对试发频道", Confirm(id))])
            .row([history_button()]));
    }

    let mut text = format!(
        "试发 · {}\n{target}\n创建于 {} 北京时间",
        state(&entry.status),
        beijing_minute(entry.created)
    );
    if let Some(first) = entry.first.filter(|n| *n > 0) {
        text.push_str(&format!("\n已确认的消息编号　{first}"));
        if let Some(internal) = entry.chat_id.to_string().strip_prefix("-100").filter(|s| !s.is_empty()) {
            text.push_str(&format!("\nhttps://t.me/c/{internal}/{first}"));
        }
    }
    if let Some(code) = entry.code.as_deref() {
        let reason = match code {
            "telegram_429" => "Telegram 要求暂停发送，本次不会自动重试。".into(),
            "telegram_unreachable" => "未能连接 Telegram，本次不会自动重试。".into(),
            "trial_cooldown" => "账号或频道正在等待发送。".into(),
            "test_delivery_revoked" => "帖子或权限已变化，已停止试发。".into(),
            "test_delivery_interrupted" => "试发途中断开，无法确定是否送达。".into(),
            "trial_confirm_sent" | "trial_confirm_not_sent" => "已人工核对，未重新发送。".into(),
            other => error_text(other),
        };
        text.push_str(&format!("\n{reason}"));
    }
    let mut buttons = Vec::new();
    match entry.status.as_str() {
        "sending" => buttons.push(button("刷新状态", View(id, 0))),
        "expired" => text.push_str("\n请从转发日志详情重新预览。"),
        "uncertain" => {
            text.push_str("\n请先到频道逐段核对，不要重复发送。");
            let choice = |label: &str, sent| button(label, Review { id: id.clone(), sent, confirmed: false });
            buttons.push(choice("已完整收到", true));
            if !entry.evidence {
                buttons.push(choice("一条都没收到", false));
            }
        }
        _ => {}
    }
    let mut links = vec![history_button()];
    if let Some(source) = entry.source {
        links.push(btn("查看原日志", Action::Record(source)));
    }
    Ok(Page::new(text).row(buttons).row(links))
}
