//! 转发日志，以及结果不明时的人工核对。

use anyhow::Result;
use rusqlite::{Connection, params};

use super::super::{
    Bot, Session,
    ui::{Action, Cursor, Page, Verdict, btn, clean},
};
use crate::{
    clock,
    delivery::{Task, error_text},
    rules::refuse,
    store::{StoredPost, audit, list},
};

const PAGE_SIZE: usize = 6;
const CHANGED: &str = "记录已变化，请重新打开核对。";
const STATES: [(&str, &str); 6] = [
    ("sent", "成功"),
    ("queued", "排队"),
    ("processing", "发送中"),
    ("uncertain", "待核对"),
    ("failed", "失败"),
    ("skipped", "跳过"),
];

fn state_label(status: &str) -> &str {
    STATES.iter().find(|(key, _)| *key == status).map_or(status, |(_, label)| label)
}

fn icon(status: &str) -> &'static str {
    match status {
        "sent" => "✅",
        "queued" | "processing" => "⏳",
        "uncertain" => "❓",
        "failed" => "❌",
        _ => "⏭",
    }
}

fn load(db: &Connection, session: &Session, id: &str) -> Result<Option<Task>> {
    Ok(Task::load(db, id)?.filter(|task| task.workspace_id == session.space.id))
}

/// 不能重试的原因。空表示可以。
fn retry_blocker(session: &Session, task: &Task, post: Option<&StoredPost>) -> Option<String> {
    let allowed = match task.status.as_str() {
        "failed" => session.role().operates(),
        "uncertain" => session.role().manages(),
        _ => false,
    };
    if !allowed {
        return Some("当前状态或权限不能重试。".into());
    }
    if task.has_evidence() {
        return Some("已收到过发送回执，重试会造成重复。缺少的部分请手动补发。".into());
    }
    match post.map(|post| task.eligibility(post)) {
        Some(Ok(())) => None,
        Some(Err(code)) => Some(format!("暂时不能重试：{}。", error_text(code))),
        None => Some(CHANGED.into()),
    }
}

impl Bot {
    pub(super) fn records(
        &self,
        session: &Session,
        status: Option<&'static str>,
        trail: Vec<Cursor>,
    ) -> Result<Page> {
        let space = &session.space.id;
        let (counts, mut rows) = self.store.read(|db| {
            let sql = "SELECT status, count(*) FROM delivery_tasks WHERE workspace_id = ?1 GROUP BY status";
            let counts: Vec<(String, i64)> = list(db, sql, [space], |row| Ok((row.get(0)?, row.get(1)?)))?;
            let sql = "SELECT t.id, t.status, t.updated_at, s.username, c.title,
                    CASE WHEN t.content_verified AND t.variant_id IS NULL THEN substr(p.text, 1, 80) ELSE '' END
                 FROM delivery_tasks t JOIN x_posts p ON p.id = t.post_id JOIN x_sources s ON s.id = p.x_source_id
                 JOIN telegram_channels c ON c.id = t.channel_id
                 WHERE t.workspace_id = ?1 AND (?2 IS NULL OR t.status = ?2)
                 AND (?3 IS NULL OR (t.updated_at, t.id) < (?3, ?4))
                 ORDER BY t.updated_at DESC, t.id DESC LIMIT ?5";
            let after = trail.last();
            let args = params![space, status, after.map(|c| &c.0), after.map(|c| &c.1), PAGE_SIZE as i64 + 1];
            let rows = list(db, sql, args, |row| {
                Ok([
                    row.get::<_, String>(0)?,
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                ])
            })?;
            Ok((counts, rows))
        })?;
        let more = rows.len() > PAGE_SIZE;
        rows.truncate(PAGE_SIZE);

        let mut page = Page::new(match status {
            Some(status) => format!("📊 转发日志 · {}", state_label(status)),
            None => "📊 转发日志".to_owned(),
        });
        if rows.is_empty() {
            page.text.push_str("\n暂无记录。");
        }
        for (index, [id, state, updated, username, title, text]) in rows.iter().enumerate() {
            let time = clock::parse(updated).map(clock::beijing_minute).unwrap_or_default();
            let time = time.get(5..).unwrap_or_default();
            let number = index + 1;
            let excerpt = if text.trim().is_empty() { "（无文字）".into() } else { clean(text, 36) };
            page.text.push_str(&format!(
                "\n\n{number}. {} {time}　@{username} → {}\n{excerpt}",
                icon(state),
                clean(title, 16)
            ));
            page = page.row([btn(format!("{number} · {}", state_label(state)), Action::Record(id.clone()))]);
        }
        // 六条记录的按钮并成两行，页面不至于太长。
        let buttons: Vec<_> = page.rows.drain(..).flatten().collect();
        page.rows = buttons.chunks(3).map(<[_]>::to_vec).collect();

        let mut turns = Vec::new();
        if !trail.is_empty() {
            let previous = trail[..trail.len() - 1].to_vec();
            turns.push(btn("上一页", Action::Records { status, trail: previous }));
        }
        if let Some(last) = rows.last().filter(|_| more) {
            let mut next = trail.clone();
            next.push((last[2].clone(), last[0].clone()));
            turns.push(btn("下一页", Action::Records { status, trail: next }));
        }
        page = page.row(turns);

        // 只列出真有记录的状态。
        let filters: Vec<_> = STATES
            .iter()
            .filter(|(key, _)| status != Some(*key))
            .filter_map(|(key, label)| {
                let count = counts.iter().find(|(state, _)| state == key)?.1;
                Some(btn(
                    format!("{label} {count}"),
                    Action::Records { status: Some(key), trail: Vec::new() },
                ))
            })
            .collect();
        for row in filters.chunks(3) {
            page = page.row(row.to_vec());
        }
        if status.is_some() {
            page = page.row([btn("全部", Action::Records { status: None, trail: Vec::new() })]);
        }
        Ok(page)
    }

    pub(super) fn record(&self, session: &Session, id: &str, notice: &str) -> Result<Page> {
        let (task, post) = self.store.read(|db| {
            let task = load(db, session, id)?;
            let post = task.as_ref().map(|task| StoredPost::get(db, &task.post_id)).transpose()?.flatten();
            Ok((task, post))
        })?;
        let Some(task) = task else { return refuse(CHANGED) };
        let mut text = format!(
            "{notice}{} {}\n@{} → {}",
            icon(&task.status),
            state_label(&task.status),
            task.source_username,
            clean(&task.channel_title, 30)
        );
        if let Some(code) = &task.error {
            text.push_str(&format!("\n原因　{}", error_text(code)));
        }
        if let Some(at) = task.next_attempt_at.filter(|_| task.status == "queued") {
            text.push_str(&format!("\n预计　{} 后发送", clock::beijing_minute(at)));
        }
        text.push_str(&format!("\n发帖　{}", clock::beijing_minute(task.post_created_at)));
        if let Some(updated) = clock::parse(&task.updated_at) {
            text.push_str(&format!("\n更新　{}", clock::beijing_minute(updated)));
        }
        if task.status == "uncertain" {
            let known = task.receipts.iter().filter(|part| part["complete"] == true).count();
            let progress = if known > 0 {
                format!("频道已收到 {known} 段，其余不确定。")
            } else {
                String::new()
            };
            text.push_str(&format!("\n\n{progress}请先到频道看是否已收到，再点下方按钮。"));
        }
        text.push_str(&format!("\n\n原帖 {}", task.post_url()));
        if let Some(url) = task.message_url() {
            text.push_str(&format!("\n频道消息 {url}"));
        }

        let review = |label: &str, verdict| {
            let (id, seen) = (task.id.clone(), task.updated_at.clone());
            btn(label, Action::Review { id, seen, verdict, confirmed: false })
        };
        let mut buttons = Vec::new();
        if task.status == "uncertain" && session.role().manages() {
            buttons.push(review("✅ 已完整收到", Verdict::Sent));
        }
        if retry_blocker(session, &task, post.as_ref()).is_none() {
            buttons.push(review("🔁 没收到，重试", Verdict::Retry));
        }
        let back = btn("📊 日志列表", Action::Records { status: None, trail: Vec::new() });
        Ok(Page::new(text).row(buttons).row([back]))
    }

    pub(super) async fn review(
        &self,
        session: &Session,
        id: String,
        seen: String,
        verdict: Verdict,
        confirmed: bool,
    ) -> Result<Page> {
        if !confirmed {
            let (text, label) = match verdict {
                Verdict::Sent => ("确认频道里已经完整收到这条帖子？\n标记后不会再发送。", "确认已收到"),
                Verdict::Retry => {
                    ("确认频道里一条都没收到？\n如果其实已经收到，重试会造成重复发布。", "确认没收到，重试")
                }
            };
            let back = Action::Record(id.clone());
            let action = Action::Review { id, seen, verdict, confirmed: true };
            return Ok(Page::new(text).row([btn(label, action)]).row([btn("再核对一下", back)]));
        }
        if verdict == Verdict::Retry {
            let channel = self.store.read(|db| Ok(load(db, session, &id)?.map(|task| task.channel_id)))?;
            let Some(channel) = channel else { return refuse(CHANGED) };
            self.require_publisher(session, &channel).await?;
        }
        self.store.write(|db| {
            let Some(task) = load(db, session, &id)?.filter(|task| task.updated_at == seen) else {
                return refuse(CHANGED);
            };
            let now = clock::now_text();
            let action = match verdict {
                Verdict::Sent => {
                    session.must_manage()?;
                    if task.status != "uncertain" {
                        return refuse(CHANGED);
                    }
                    db.execute(
                        "UPDATE delivery_tasks SET status = 'sent', review_action = 'confirm_sent',
                         reviewed_by_user_id = ?2, reviewed_at = ?3, next_attempt_at = NULL, updated_at = ?3
                         WHERE id = ?1",
                        params![id, session.user.id, now],
                    )?;
                    "delivery.confirm_sent"
                }
                Verdict::Retry => {
                    let post = StoredPost::get(db, &task.post_id)?;
                    if let Some(reason) = retry_blocker(session, &task, post.as_ref()) {
                        return refuse(&reason);
                    }
                    db.execute(
                        "UPDATE delivery_tasks SET status = 'queued', attempt_count = 0, next_attempt_at = NULL,
                         last_error_code = NULL, review_action = 'retry', reviewed_by_user_id = ?2, reviewed_at = ?3,
                         updated_at = ?3 WHERE id = ?1",
                        params![id, session.user.id, now],
                    )?;
                    "delivery.retry_requested"
                }
            };
            let actor = Some(session.user.id.as_str());
            audit(db, action, actor, Some(&session.space.id), ("delivery_task", &id))
        })?;
        self.store.work.notify_one();
        self.record(session, &id, if verdict == Verdict::Sent { "已标记为成功\n" } else { "已重新排队\n" })
    }
}
