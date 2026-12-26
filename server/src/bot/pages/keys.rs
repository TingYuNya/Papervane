//! 管理员私钥。原文只进一次复制按钮，不进按钮动作、页面正文、数据库或日志。

use anyhow::Result;
use chrono::Duration;
use rand::distr::{Alphanumeric, SampleString};
use rusqlite::{Transaction, params};
use sha2::{Digest, Sha256};
use uuid::Uuid;

use super::super::{
    Bot, Session,
    ui::{Action, Button, Page, btn, short},
};
use crate::{
    clock::{self, Stamp},
    config::Secret,
    rules::{OWNER, refuse},
    store::{
        KeyAuthority, User, audit, exists, find, key_account, list, new_id, optional_stamp, reset_access,
        revoke_delegations,
    },
};

const PREFIX: &str = "pvadmin_";
const TARGETED: &str = "pvadmin_user.";
const DAYS: [i64; 4] = [1, 7, 30, 90];
const LIMIT: usize = 6;
const RIGHTS: &str = "完整平台管理员权限，可管理所有空间、继续发放私钥，转发不受 5 分钟间隔限制。";
const REFRESH: &str = "网页需重新登录，未完成的频道选择需重新发起。";
const CHANGED: &str = "管理员授权已变化，请重新打开私钥管理。";
const BAD_ID: &str = "请重新发放，填写对方的 Telegram 数字 ID，不能填写自己的 ID。";

// 第一个参数是分支根。列表不含自己的授权，撤销则连根一起处理。UNION 防止旧数据意外成环。
const TREE: &str = "WITH RECURSIVE branch(id) AS (
    SELECT ?1 UNION SELECT k.id FROM forward_keys k JOIN branch b ON k.parent_key_id = b.id)";

#[derive(Clone, Debug)]
pub(crate) enum KeyAction {
    Menu,
    RedeemInput,
    Manage(usize),
    Issue { authority: KeyAuthority, days: Option<i64>, step: IssueStep },
    Revoke { authority: KeyAuthority, id: String, who: Option<i64>, page: usize, confirmed: bool },
}

#[derive(Clone, Debug)]
pub(crate) enum IssueStep {
    Review,
    Target,
    RecipientInput,
    Create { recipient: Option<i64>, request: Uuid },
}

fn button(label: impl Into<String>, action: KeyAction) -> Button {
    btn(label, Action::Keys(action))
}

fn back(page: usize) -> Button {
    button("返回私钥管理", KeyAction::Manage(page))
}

fn duration(days: Option<i64>) -> String {
    days.map_or_else(|| "永久".to_owned(), |days| format!("{days} 天"))
}

fn expiry(until: Option<Stamp>) -> String {
    until.map_or_else(|| "永久有效".to_owned(), |t| format!("有效至 {} 北京时间", clock::beijing_minute(t)))
}

fn menu(authority: Option<KeyAuthority>) -> Page {
    if let Some(auth) = authority {
        return Page::new(format!("你是平台管理员，{}。\n{RIGHTS}", expiry(auth.expires)))
            .row([button("私钥管理", KeyAction::Manage(0))]);
    }
    Page::new(format!(
        "管理员私钥 · 普通用户\n同一账号跨频道每 5 分钟转发一帖，其他帖子排队。\n\
         兑换后，本人账号将获得{RIGHTS}\n{REFRESH}\n\n\
         确认接受后，请直接发送平台管理员给你的 {PREFIX} 开头的私钥，发送即兑换。\n\
         切勿发送钱包私钥、密码或机器人令牌。机器人会尝试删除输入，请手动清理残留消息。"
    ))
    .ask(Action::Keys(KeyAction::RedeemInput))
}

impl Bot {
    pub(in crate::bot) async fn keys_page(
        &self,
        session: &Session,
        action: KeyAction,
        text: Option<&str>,
    ) -> Result<Page> {
        let user = &session.user;
        let mut granted = false;
        // BEGIN IMMEDIATE 后再查权限，创建、兑换和递归撤销之间不能插入另一次操作。
        let page = self.store.write(|db| {
            let now = clock::now();
            let Some(account) = key_account(db, &user.id, now)?.filter(|a| a.telegram_id == user.telegram_id)
            else {
                return refuse("请使用正式 Telegram 账号重新登录。");
            };
            let authority = account.authority;
            match action {
                KeyAction::Menu => Ok(menu(authority)),
                KeyAction::RedeemInput if authority.is_some() => refuse("你已是平台管理员，不能重复兑换。"),
                KeyAction::RedeemInput => {
                    let (page, success) = redeem(db, user, text.unwrap_or_default(), now)?;
                    granted = success;
                    Ok(page)
                }
                KeyAction::Manage(page) => match authority {
                    Some(auth) => manage(db, auth, page, now),
                    None => refuse(CHANGED),
                },
                KeyAction::Issue { authority: auth, days, step } if authority.as_ref() == Some(&auth) => {
                    issue(db, user, auth, days, step, text, now)
                }
                KeyAction::Revoke { authority: auth, id, who, page, confirmed }
                    if authority.as_ref() == Some(&auth) =>
                {
                    let seen = records(db, &auth, Some(&id), 0, now)?.pop();
                    if !seen.is_some_and(|r| r.state.revocable() && r.who == who) {
                        return refuse("私钥状态已变化或无权撤销，请刷新列表并重新确认。");
                    }
                    if !confirmed {
                        let person = who.map_or(String::new(), |id| format!("（用户 {id}）"));
                        let confirm = KeyAction::Revoke { authority: auth, id: id.clone(), who, page, confirmed: true };
                        return Ok(Page::new(format!(
                            "撤销私钥 #{}{person}？\n该私钥及其派生的所有私钥和管理员权限都将失效。此操作不可恢复。",
                            short(&id)
                        ))
                        .row([button("确认撤销", confirm)])
                        .row([back(page)]));
                    }
                    revoke(db, &user.id, &id, now)?;
                    Ok(Page::new(format!("已撤销私钥 #{}。受影响用户的{REFRESH}", short(&id))).row([back(page)]))
                }
                _ => refuse(CHANGED),
            }
        })?;
        if granted {
            self.store.work.notify_one();
        }
        Ok(page)
    }
}

struct Record {
    id: String,
    days: Option<i64>,
    who: Option<i64>,
    state: KeyState,
}

enum KeyState {
    Pending(Stamp),
    Active(Option<Stamp>),
    Expired,
    Revoked,
}

impl KeyState {
    fn revocable(&self) -> bool {
        matches!(self, Self::Pending(_) | Self::Active(_))
    }
}

fn records(
    db: &Transaction,
    auth: &KeyAuthority,
    id: Option<&str>,
    page: usize,
    now: Stamp,
) -> Result<Vec<Record>> {
    let sql = format!(
        "{TREE} SELECT k.id, k.duration_days, u.telegram_id, k.revoked_at IS NOT NULL,
            k.redeemed_at IS NOT NULL, k.redeem_before, k.expires_at, k.expires_at IS NULL
         FROM forward_keys k LEFT JOIN telegram_users u ON u.id = k.redeemed_by_user_id
         WHERE (?1 IS NULL OR (k.id != ?1 AND k.id IN branch)) AND (?2 IS NULL OR k.id = ?2)
         ORDER BY k.created_at DESC, k.id DESC LIMIT ?3 OFFSET ?4"
    );
    list(db, &sql, params![auth.grant, id, LIMIT + 1, page * LIMIT], |row| {
        let who: Option<i64> = row.get(2)?;
        let redeemed: bool = row.get(4)?;
        let until = optional_stamp(row, if redeemed { 6 } else { 5 })?;
        let state = match (redeemed, who, until) {
            _ if row.get(3)? => KeyState::Revoked,
            (false, None, Some(t)) if t > now => KeyState::Pending(t),
            (true, Some(_), Some(t)) if t > now => KeyState::Active(Some(t)),
            (true, Some(_), None) if row.get(7)? => KeyState::Active(None),
            _ => KeyState::Expired,
        };
        Ok(Record { id: row.get(0)?, days: row.get(1)?, who, state })
    })
}

fn manage(db: &Transaction, auth: KeyAuthority, page: usize, now: Stamp) -> Result<Page> {
    let mut result = Page::new("私钥管理 · 每把仅可兑换一次\n选择管理员期限，从兑换时开始计算。");
    let choice = |days| {
        button(duration(days), KeyAction::Issue { authority: auth.clone(), days, step: IssueStep::Review })
    };
    let mut buttons = DAYS.map(|d| choice(Some(d))).to_vec();
    if let Some(t) = auth.expires {
        result
            .text
            .push_str(&format!("\n你发出的私钥及授权最晚于 {} 北京时间失效。", clock::beijing_minute(t)));
    } else {
        buttons.push(choice(None));
    }
    let second = buttons.split_off(2);
    result = result.row(buttons).row(second);
    let items = records(db, &auth, None, page, now)?;
    result.text.push_str(&format!("\n\n发放记录 · 第 {} 页", page + 1));
    if items.is_empty() {
        result.text.push_str("\n暂无记录。");
    }
    let more = items.len() > LIMIT;
    for item in items.into_iter().take(LIMIT) {
        let (status, date) = match item.state {
            KeyState::Pending(t) => {
                ("待兑换", Some(format!("兑换截止 {} 北京时间", clock::beijing_minute(t))))
            }
            KeyState::Active(until) => ("已生效", Some(expiry(until))),
            KeyState::Expired => ("已到期", None),
            KeyState::Revoked => ("已撤销", None),
        };
        let label = format!("#{} · {} · {status}", short(&item.id), duration(item.days));
        result.text.push_str(&format!("\n{label}"));
        if let Some(who) = item.who {
            result.text.push_str(&format!(" · 用户 {who}"));
        }
        if let Some(date) = date {
            result.text.push_str(&format!("\n{date}"));
            let revoke = KeyAction::Revoke {
                authority: auth.clone(),
                id: item.id,
                who: item.who,
                page,
                confirmed: false,
            };
            result = result.row([button(format!("撤销 {label}"), revoke)]);
        }
    }
    let mut turns = Vec::new();
    if page > 0 {
        turns.push(button("上一页", KeyAction::Manage(page - 1)));
    }
    if more {
        turns.push(button("下一页", KeyAction::Manage(page + 1)));
    }
    Ok(result.row(turns))
}

fn recipient(input: &str, sender: i64) -> Result<i64> {
    let input = input.trim();
    if input.len() <= 16
        && !input.starts_with('0')
        && input.bytes().all(|b| b.is_ascii_digit())
        && let Ok(id) = input.parse::<i64>()
        && (1..1 << 52).contains(&id)
        && id != sender
    {
        return Ok(id);
    }
    refuse(BAD_ID)
}

fn issue(
    db: &Transaction,
    user: &User,
    auth: KeyAuthority,
    days: Option<i64>,
    step: IssueStep,
    text: Option<&str>,
    now: Stamp,
) -> Result<Page> {
    if days.is_some_and(|d| !DAYS.contains(&d)) || (auth.expires.is_some() && days.is_none()) {
        return refuse("不能发放该期限的私钥，请重新选择。");
    }
    let action = |step| KeyAction::Issue { authority: auth.clone(), days, step };
    let target = match step {
        IssueStep::Target => {
            return Ok(Page::new("请单独发送领取人的 Telegram 数字 ID，不要填写用户名、手机号或私钥。")
                .ask(Action::Keys(action(IssueStep::RecipientInput)))
                .row([back(0)]));
        }
        IssueStep::Review => None,
        IssueStep::RecipientInput => Some(recipient(text.unwrap_or_default(), user.telegram_id)?),
        IssueStep::Create { recipient, request } => {
            if recipient.is_some_and(|id| !(1..1 << 52).contains(&id) || id == user.telegram_id) {
                return refuse(BAD_ID);
            }
            let deadline = now + Duration::days(7);
            let deadline = auth.expires.map_or(deadline, |t| deadline.min(t));
            let id = new_id();
            let prefix = if recipient.is_some() { TARGETED } else { PREFIX };
            let raw = Secret::new(format!("{prefix}{}", Alphanumeric.sample_string(&mut rand::rng(), 43)));
            let saved = db.execute(
                "INSERT INTO forward_keys (id, token_hash, client_request_id, parent_key_id, created_by_user_id,
                 created_at, duration_days, redeem_before) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
                 ON CONFLICT(client_request_id) DO NOTHING",
                params![id, digest(raw.expose(), recipient), request.to_string(), auth.grant, user.id,
                        clock::text(now), days, clock::text(deadline)],
            )?;
            if saved == 0 {
                return refuse("该请求已处理，私钥无法再次查看。若未收到，请先到发放记录核对。");
            }
            audit(db, "platform.key.created", Some(&user.id), None, ("forward_key", &id))?;
            let who = recipient.map_or(String::new(), |n| format!("仅 Telegram 用户 {n} 可以兑换。\n"));
            let mut page = Page::new(format!(
                "管理员私钥 #{} · {}\n{who}兑换截止 {} 北京时间。\n\
                 仅本条消息可复制私钥，请私发给可信任的人，复制后请删除消息。\n\
                 对方可在「设置」→「管理员私钥」兑换。如无法复制，请先撤销这把私钥。",
                short(&id),
                duration(days),
                clock::beijing_minute(deadline)
            ));
            page.copy_text = Some(raw);
            let revoke = KeyAction::Revoke { authority: auth, id, who: None, page: 0, confirmed: false };
            return Ok(page.row([button("撤销这把私钥", revoke)]).row([back(0)]));
        }
    };
    let who = target.map_or_else(|| "第一个兑换者".to_owned(), |n| format!("仅 Telegram 用户 {n}"));
    let mut page = Page::new(format!(
        "确认生成管理员私钥（{}）？\n{who}将获得{RIGHTS}\n限 7 天内兑换一次，权限从兑换时生效。",
        duration(days)
    ));
    if let Some(t) = auth.expires {
        page.text.push_str(&format!("\n兑换和授权均不晚于 {} 北京时间。", clock::beijing_minute(t)));
    }
    if target.is_none() {
        page = page.row([button("🔒 指定领取人", action(IssueStep::Target))]);
    }
    let create = action(IssueStep::Create { recipient: target, request: Uuid::new_v4() });
    Ok(page.row([button("确认生成", create)]).row([back(0)]))
}

/// 与旧版摘要一致。指定领取人时只把数字 ID 加入摘要，私钥与待兑换记录均不携带该编号。
fn digest(raw: &str, recipient: Option<i64>) -> String {
    let mut hash = Sha256::new();
    hash.update(raw);
    if let Some(id) = recipient {
        hash.update(format!(":{id}"));
    }
    format!("{:x}", hash.finalize())
}

fn redeem(db: &Transaction, user: &User, raw: &str, now: Stamp) -> Result<(Page, bool)> {
    let sql = "SELECT 1 FROM audit_logs WHERE actor_user_id = ?1 AND action = 'platform.key.invalid'
               AND created_at > ?2 LIMIT 1 OFFSET 4";
    if exists(db, sql, params![user.id, clock::text(now - Duration::minutes(10))])? {
        return refuse("尝试次数过多，请 10 分钟后重试。如消息仍在，请手动删除。");
    }
    if let Some(page) = claim(db, user, raw.trim(), now)? {
        return Ok((page, true));
    }
    // 失败也要提交审计，不能因返回错误而回滚计数。
    audit(db, "platform.key.invalid", Some(&user.id), None, ("forward_key", ""))?;
    let page = Page::new("私钥无效、已使用或已失效，请核对或联系发放人。如消息仍在，请手动删除。")
        .row([button("重新输入", KeyAction::Menu)]);
    Ok((page, false))
}

fn claim(db: &Transaction, user: &User, raw: &str, now: Stamp) -> Result<Option<Page>> {
    let targeted = raw.starts_with(TARGETED);
    let Some(code) = raw.strip_prefix(if targeted { TARGETED } else { PREFIX }) else { return Ok(None) };
    if code.len() != 43 || !code.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-')) {
        return Ok(None);
    }
    let sql = "SELECT id, created_by_user_id, parent_key_id, duration_days, redeem_before
        FROM forward_keys WHERE token_hash = ?1 AND revoked_at IS NULL AND redeemed_at IS NULL
        AND redeemed_by_user_id IS NULL AND created_by_user_id != ?2";
    let hash = digest(raw, targeted.then_some(user.telegram_id));
    let key = find(db, sql, params![hash, user.id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, Option<String>>(2)?,
            row.get::<_, Option<i64>>(3)?,
            optional_stamp(row, 4)?,
        ))
    })?;
    let Some((id, issuer, parent, days, Some(deadline))) = key else { return Ok(None) };
    if deadline <= now || days.is_some_and(|d| !DAYS.contains(&d)) {
        return Ok(None);
    }
    let Some(auth) = key_account(db, &issuer, now)?.and_then(|a| a.authority) else { return Ok(None) };
    if auth.grant != parent || (auth.expires.is_some() && days.is_none()) {
        return Ok(None);
    }
    let expiry_at = days.map(|d| {
        let until = now + Duration::days(d);
        auth.expires.map_or(until, |cap| cap.min(until))
    });
    db.execute(
        "UPDATE forward_keys SET redeemed_by_user_id = ?2, redeemed_at = ?3, expires_at = ?4 WHERE id = ?1",
        params![id, user.id, clock::text(now), expiry_at.map(clock::text)],
    )?;
    reset_access(db, &user.id, now)?;
    // 唤醒本人因冷却排队的帖子。保留上次占用的名额，以免立刻撤销时绕过冷却。
    db.execute(
        &format!(
            "UPDATE delivery_tasks SET next_attempt_at = NULL, last_error_code = NULL
            WHERE status = 'queued' AND last_error_code = 'forward_cooldown' AND telegram_message_id IS NULL
            AND subscription_id IN (SELECT r.id FROM subscriptions r JOIN workspaces w
                ON r.workspace_id = w.id WHERE {OWNER} = ?1)"
        ),
        [&user.id],
    )?;
    audit(db, "platform.key.redeemed", Some(&user.id), None, ("forward_key", &id))?;
    Ok(Some(Page::new(format!(
        "已获得平台管理员权限，{}。若消息仍在，请手动删除。\n{REFRESH}",
        expiry(expiry_at)
    ))))
}

fn revoke(db: &Transaction, actor: &str, id: &str, now: Stamp) -> Result<()> {
    let sql = format!(
        "{TREE} UPDATE forward_keys SET revoked_at = ?2, revoked_by_user_id = ?3
         WHERE id IN branch AND revoked_at IS NULL RETURNING
         CASE WHEN redeemed_at IS NOT NULL AND (expires_at IS NULL OR expires_at > ?2)
              THEN redeemed_by_user_id END"
    );
    let users = list(db, &sql, params![id, clock::text(now), actor], |row| row.get::<_, Option<String>>(0))?;
    for user in users.iter().flatten() {
        revoke_delegations(db, user, now)?;
    }
    audit(db, "platform.key.revoked", Some(actor), None, ("forward_key", id))
}
