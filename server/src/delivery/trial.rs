//! 试发借用正式投递的排版、附件、逐段发送和回执校验。只有显式确认才能领取一次，
//! 所有状态都写在 test_deliveries，不能把试发变成可自动重试的正式任务。

use super::*;
use crate::{
    manage::{self, Actor},
    preferences,
    rules::{Refused, refuse},
    store::{self, Role, User, exists, find, new_id, user_by_telegram, workspaces},
};
use sha2::{Digest, Sha256};

const CHANGED: &str = "预览或权限已变化，请重新选择帖子和频道。";
const MISSING: &str = "找不到你的试发记录。";
pub(crate) const PAGE_SIZE: usize = 6;

pub(super) struct TrialClaim {
    user: User,
    role: Role,
    source: String,
    snapshot: String,
    bot: String,
    already_sent: bool,
}

pub(crate) struct Entry {
    pub id: String,
    pub channel: String,
    pub title: String,
    pub chat_id: i64,
    pub status: String,
    pub created: Stamp,
    pub expires: Stamp,
    pub code: Option<String>,
    pub first: Option<i64>,
    pub evidence: bool,
    pub source: Option<String>,
    started: Option<String>,
    snapshot: String,
}

pub(crate) struct Preview {
    pub pages: Vec<String>,
    pub messages: usize,
    pub already_sent: bool,
}

/// 权限查询和确认可能相隔数分钟，不能沿用进入菜单时的身份。
fn manager(db: &Connection, actor: Actor) -> Result<User> {
    actor.must_manage()?;
    let user =
        user_by_telegram(db, actor.user.telegram_id)?.filter(|u| u.telegram_id > 0 && u.id == actor.user.id);
    let Some(user) = user else { return refuse(CHANGED) };
    if !user.admin && !workspaces(db, &user)?.iter().any(|w| w.id == actor.space && w.role.manages()) {
        return refuse(CHANGED);
    }
    Ok(user)
}

const TARGETS: &str = "FROM telegram_channels c JOIN channel_authorizations a ON a.channel_id = c.id
    JOIN workspaces w ON w.id = c.workspace_id
    WHERE c.workspace_id = ?1 AND a.telegram_user_id = ?2 AND a.verification_status = 'verified'
    AND c.status = 'active' AND c.bot_can_post AND c.telegram_chat_id < 0";

pub(crate) fn targets(db: &Connection, actor: Actor, sample: &str) -> Result<Vec<(String, String, i64)>> {
    manager(db, actor)?;
    let task = manage::task(db, actor, sample)?;
    if task.status != "sent" || !task.content_visible || task.invalid_receipts {
        return refuse("请选择已成功转发且来源已核实的历史帖子。");
    }
    let sql = format!("SELECT c.id, c.title, c.telegram_chat_id {TARGETS} ORDER BY c.created_at, c.id");
    list(db, &sql, params![actor.space, actor.user.id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
}

// 旧库里可能存在 JSON null；无法识别的回执按有发送痕迹处理。
pub(crate) const EVIDENCE: &str = "(d.telegram_message_id IS NOT NULL OR CASE
    WHEN d.receipt_parts IS NULL THEN 0
    WHEN typeof(d.receipt_parts) != 'text' OR NOT json_valid(d.receipt_parts) THEN 1
    ELSE json(d.receipt_parts) NOT IN ('null','[]') END)";

/// 已有回执时，“发送前”只能指下一段，不能把整条帖子说成未发送。
/// 旧库中同样的矛盾记录只修正展示，人工核对前保留原状态和回执。
fn reconcile(status: &str, code: Option<String>, evidence: bool) -> (&str, Option<String>) {
    if !evidence || !matches!(status, "uncertain" | "failed") {
        return (status, code);
    }
    let reason = match code.as_deref() {
        Some("delivery_preflight_timeout" | "test_delivery_preflight_timeout") => {
            "delivery_timeout_uncertain"
        }
        Some(
            "trial_confirm_not_sent"
            | "legacy_content_unverified"
            | "content_scope_unavailable"
            | "trial_cooldown"
            | "forward_cooldown"
            | "delivery_scope_mismatch"
            | "delivery_rule_mismatch",
        ) => "delivery_result_uncertain",
        _ if status == "failed" => "delivery_result_uncertain",
        _ => return (status, code),
    };
    ("uncertain", Some(reason.into()))
}

fn entries(db: &Connection, actor: Actor, id: Option<&str>, page: usize) -> Result<Vec<Entry>> {
    manager(db, actor)?;
    let sql = format!(
        "SELECT d.id, d.channel_id, c.title, c.telegram_chat_id, d.status, d.created_at, d.expires_at,
            d.error_code, d.telegram_message_id, {EVIDENCE}, d.source_delivery_id, d.snapshot, d.started_at
         FROM test_deliveries d JOIN telegram_channels c ON c.id = d.channel_id AND c.workspace_id = d.workspace_id
         WHERE d.workspace_id = ?1 AND d.created_by_user_id = ?2 AND (?3 IS NULL OR d.id = ?3)
         ORDER BY d.created_at DESC, d.id DESC LIMIT ?4 OFFSET ?5"
    );
    let args = params![actor.space, actor.user.id, id, PAGE_SIZE + 1, page.saturating_mul(PAGE_SIZE)];
    list(db, &sql, args, |r| {
        let expires = store::stamp(r, 6)?;
        let mut status: String = r.get(4)?;
        if status == "prepared" && expires <= clock::now() {
            status = "expired".into();
        }
        let evidence = r.get(9)?;
        let (status, code) = reconcile(&status, r.get(7)?, evidence);
        Ok(Entry {
            id: r.get(0)?,
            channel: r.get(1)?,
            title: r.get(2)?,
            chat_id: r.get(3)?,
            status: status.to_owned(),
            created: store::stamp(r, 5)?,
            expires,
            code,
            first: r.get(8)?,
            evidence,
            source: r.get(10)?,
            snapshot: r.get(11)?,
            started: r.get(12)?,
        })
    })
}

pub(crate) fn history(db: &Connection, actor: Actor, page: usize) -> Result<Vec<Entry>> {
    entries(db, actor, None, page)
}

pub(crate) fn lookup(db: &Connection, actor: Actor, id: &str) -> Result<Entry> {
    entries(db, actor, Some(id), 0)?.pop().map_or_else(|| refuse(MISSING), Ok)
}

/// 同帖可有多条历史记录。按帖子和目标频道判断冲突，不能换个样本或换位管理员就绕开。
fn conflicts(db: &Connection, task: &Task, continuing: bool) -> Result<bool> {
    let sql = format!(
        "SELECT d.status, {EVIDENCE} OR d.sent_at IS NOT NULL OR d.previous_telegram_message_id IS NOT NULL
         FROM delivery_tasks d
         WHERE d.workspace_id = ?1 AND d.channel_id = ?2 AND d.post_id = ?3"
    );
    let previous = find(db, &sql, params![task.workspace_id, task.channel_id, task.post_id], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, bool>(1)?))
    })?;
    let already_sent = previous.as_ref().is_some_and(|(state, _)| state == "sent");
    if !already_sent
        && previous.is_some_and(|(state, evidence)| {
            let waiting = continuing && state == "queued";
            evidence || (!waiting && !matches!(state.as_str(), "failed" | "skipped"))
        })
    {
        return refuse("这条帖子正在排队、发送或待核对，请先检查正式转发日志。");
    }
    let sql = format!(
        "SELECT 1 FROM test_deliveries d JOIN delivery_tasks o ON o.id = d.source_delivery_id
         WHERE d.workspace_id = ?1 AND d.channel_id = ?2 AND o.post_id = ?3 AND d.id != ?4
         AND (d.status IN ('sending','uncertain','sent') OR {EVIDENCE})"
    );
    if exists(db, &sql, params![task.workspace_id, task.channel_id, task.post_id, task.id])? {
        return refuse("这条帖子在该频道已有试发或待核对记录，请先检查频道，避免重复发送。");
    }
    Ok(already_sent)
}

/// 不复制原文或媒体地址到快照。确认和每次外发前，从仍有权读取的来源重建并比较摘要。
fn build(
    db: &Connection,
    actor: Actor,
    id: &str,
    sample: &str,
    channel: &str,
    bot: &str,
    continuing: bool,
) -> Result<Claim> {
    let user = manager(db, actor)?;
    let mut task = manage::task(db, actor, sample)?;
    let Some(post) = StoredPost::get(db, &task.post_id)? else { return refuse(CHANGED) };
    let Some(rule) = task.rule_id.as_deref() else { return refuse(CHANGED) };
    let preferences = preferences::load(db, rule)?;
    let permalink = task.post_x_id.rsplit(':').next().unwrap_or_default();
    if task.status != "sent"
        || task.invalid_receipts
        || !task.content_visible
        || !task.in_scope
        || !task.rule_active
        || !post.verified
        || post.restricted
        || !preferences.matches(&post.text)
        || !task.filters.is_some_and(|f| f.matches(&post))
        || !crate::source::id_number(permalink).is_some_and(|n| n > 0)
        || !crate::source::valid_username(&task.source_username)
    {
        return refuse("帖子、来源或转发规则已不可用，请选择已核实的公开帖子。");
    }
    task.attach_media &= task.filters.is_some_and(|f| f.attach_media);
    if post.text.trim().is_empty() && (!task.attach_media || post.media.is_empty()) {
        return refuse("这条帖子没有可试发的正文或附件。");
    }
    let sql = format!(
        "SELECT c.telegram_chat_id, c.title, c.publish_retry_at, c.disconnected_at, c.updated_at,
            coalesce(c.template_layout,w.template_layout) = 'text_first', a.id, a.verified_at
         {TARGETS} AND c.id = ?3"
    );
    let Some((chat, title, retry, disconnected, changed, text_first, auth, verified)) =
        find(db, &sql, params![actor.space, user.id, channel], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                store::optional_stamp(r, 2)?,
                r.get::<_, Option<String>>(3)?,
                r.get::<_, String>(4)?,
                r.get::<_, bool>(5)?,
                r.get::<_, String>(6)?,
                r.get::<_, String>(7)?,
            ))
        })?
    else {
        return refuse(CHANGED);
    };
    let rule_version = manage::rule(db, actor, rule)?.updated_at;
    task.id = id.to_owned();
    task.channel_id = channel.to_owned();
    let already_sent = conflicts(db, &task, continuing)?;
    let media: Vec<_> = post.media.iter().map(|m| json!([m.id, m.kind, m.url, m.width, m.height])).collect();
    let data = json!([
        [id, actor.space, user.id, user.telegram_id, user.admin, sample, task.updated_at, bot],
        [channel, chat, title, disconnected, changed, text_first, auth, verified, already_sent],
        [rule, rule_version, preferences.revision, preferences.template, task.attach_media],
        [
            post.id,
            post.x_post_id,
            post.source_id,
            post.author_id,
            post.x_created_at,
            post.text,
            post.short_urls,
            task.source_name,
            task.source_username,
            media
        ]
    ]);
    let digest = Sha256::digest(serde_json::to_vec(&data)?);
    let snapshot = json!({"trial_v1":format!("{digest:x}")}).to_string();
    // 构造独立的发送上下文。占用的是实际操作者的冷却名额，不能沿用原任务的回执或管理员身份。
    task.owner_id = Some(user.id.clone());
    task.chat_id = chat;
    task.channel_title = title;
    task.channel_retry_at = retry;
    task.disconnected_at = disconnected;
    task.text_first = text_first;
    task.created_at = clock::now_text();
    task.updated_at = task.created_at.clone();
    task.attempt = 1;
    task.message_id = None;
    task.sent = false;
    task.receipts.clear();
    let trial = Some(TrialClaim {
        user,
        role: actor.role,
        source: sample.to_owned(),
        snapshot,
        bot: bot.to_owned(),
        already_sent,
    });
    Ok(Claim { task, post, preferences, slot_taken: false, trial })
}

fn info(claim: &Claim) -> &TrialClaim {
    claim.trial.as_ref().expect("仅处理试发")
}

fn prepared(db: &Connection, actor: Actor, entry: &Entry, bot: &str) -> Result<Claim> {
    let Some(source) = entry.source.as_ref() else { return refuse(CHANGED) };
    if entry.status != "prepared"
        || entry.evidence
        || entry.started.is_some()
        || entry.expires <= clock::now()
    {
        return refuse("此预览已过期或已经处理，请查看试发记录。");
    }
    let claim = build(db, actor, &entry.id, source, &entry.channel, bot, false)?;
    if info(&claim).snapshot != entry.snapshot {
        return refuse(CHANGED);
    }
    Ok(claim)
}

fn log_action(db: &Connection, actor: Actor, id: &str, action: &str) -> Result<()> {
    audit(
        db,
        &format!("test_delivery.{action}"),
        Some(&actor.user.id),
        Some(actor.space),
        ("test_delivery", id),
    )
}

impl Worker {
    pub(crate) fn prepare_trial(&self, actor: Actor, sample: &str, channel: &str) -> Result<String> {
        self.store.write(|db| {
            let id = new_id();
            let claim = build(db, actor, &id, sample, channel, &self.settings.bot_username, false)?;
            let now = clock::now();
            db.execute(
                "INSERT INTO test_deliveries (id, workspace_id, created_by_user_id, channel_id,
                 source_delivery_id, status, snapshot, created_at, expires_at)
                 VALUES (?1,?2,?3,?4,?5,'prepared',?6,?7,?8)",
                params![
                    id,
                    actor.space,
                    actor.user.id,
                    channel,
                    sample,
                    info(&claim).snapshot,
                    clock::text(now),
                    clock::text(now + clock::seconds(300))
                ],
            )?;
            log_action(db, actor, &id, "prepared")?;
            Ok(id)
        })
    }

    pub(crate) fn preview_trial(&self, actor: Actor, entry: &Entry) -> Result<Preview> {
        let claim = self.store.read(|db| prepared(db, actor, entry, &self.settings.bot_username))?;
        let already_sent = info(&claim).already_sent;
        let mut payload = self.trial_payload(&claim);
        if claim.task.attach_media {
            payload.media = claim.post.media.iter().map(|m| Kind::from_stored(&m.kind)).collect();
        }
        let plan = compose::plan(&payload);
        let mut pages = Vec::new();
        for (n, message) in plan.iter().enumerate() {
            let p = &message.params;
            let text = [&p["text"], &p["caption"], &p["media"][0]["caption"]]
                .into_iter()
                .find_map(Value::as_str)
                .unwrap_or("（仅附件）");
            for part in compose::split(text, 2100) {
                pages.push(format!("第 {} 段 · {} 个附件\n{part}", n + 1, message.media.len()));
            }
        }
        Ok(Preview { pages, messages: plan.len(), already_sent })
    }

    pub(crate) async fn send_trial(self: &Arc<Self>, actor: Actor<'_>, id: &str) -> Result<()> {
        let active = self.trials.clone().read_owned().await;
        let claim = self.store.write(|db| {
            let entry = lookup(db, actor, id)?;
            let claim = prepared(db, actor, &entry, &self.settings.bot_username)?;
            let trial = info(&claim);
            if exists(
                db,
                "SELECT 1 FROM test_deliveries WHERE channel_id = ?1
                AND (status = 'sending' OR (?2 = 0 AND started_at > ?3))",
                params![entry.channel, trial.user.admin, clock::text(clock::now() - clock::seconds(60))],
            )? {
                return refuse("频道正在试发或距上次试发不足 60 秒，请稍后再试。");
            }
            if let Some(until) = cooldown::wait_until(db, &claim.task, false)? {
                let wait = (until - clock::now()).num_seconds().max(0) + 1;
                return refuse(&format!("账号或频道正在等待发送，请至少等 {wait} 秒后重新确认。"));
            }
            let changed = db.execute(
                "UPDATE test_deliveries SET status = 'sending', started_at = ?2
                 WHERE id = ?1 AND status = 'prepared' AND expires_at > ?2 AND started_at IS NULL",
                params![id, claim.task.updated_at],
            )?;
            if changed != 1 {
                return refuse(CHANGED);
            }
            log_action(db, actor, id, "confirmed")?;
            Ok(claim)
        })?;
        // 快速完成时直接展示结果。慢请求留在后台，用户可从记录页刷新，不阻塞私聊和其他频道。
        let worker = Arc::clone(self);
        let mut job = tokio::spawn(async move {
            let _active = active;
            if worker.run_trial(claim).await.is_err() {
                log::error!("试发结果保存失败，请检查数据文件并到频道核对");
            }
        });
        if let Ok(result) = tokio::time::timeout(Duration::from_millis(250), &mut job).await {
            result?;
        }
        Ok(())
    }

    async fn run_trial(&self, mut claim: Claim) -> Result<()> {
        let in_flight = AtomicBool::new(false);
        let work = self.deliver(&mut claim, &in_flight);
        let outcome = match tokio::time::timeout(self.settings.timeout, work).await {
            Ok(outcome) => outcome,
            Err(_) if in_flight.load(Ordering::SeqCst) => {
                Outcome::Uncertain("delivery_timeout_uncertain".into())
            }
            Err(_) => Outcome::Skipped("delivery_preflight_timeout"),
        };
        self.store.write(|db| finish(db, &claim, outcome))?;
        self.store.work.notify_one();
        Ok(())
    }
}

fn actor(claim: &Claim) -> Actor<'_> {
    Actor { user: &info(claim).user, space: &claim.task.workspace_id, role: info(claim).role }
}

/// 组装附件和发送上一段都可能耗时。每次外发前向 Telegram 核实发起人仍有发布权限，
/// 随后由 confirm 在本地事务里复查归属、内容和冷却。权限请求本身不会发布消息。
pub(super) async fn recheck(worker: &Worker, claim: &Claim) -> Result<(), Stop> {
    let Some(trial) = &claim.trial else { return Ok(()) };
    let user = trial.user.telegram_id;
    let params = json!({"chat_id": claim.task.chat_id, "user_id": user});
    match worker.telegram.call("getChatMember", params, Vec::new()).await {
        Ok(member) if crate::patrol::can_post(&member, user) == Some(true) => Ok(()),
        Err(error @ TelegramError::Rejected { code: 429, .. }) => Err(Stop::Telegram(error)),
        Ok(_) | Err(TelegramError::Rejected { code: 400 | 403, .. }) => {
            Err(Stop::Withdrawn("test_delivery_revoked"))
        }
        Err(_) => Err(Stop::Withdrawn("telegram_unreachable")),
    }
}

pub(super) fn confirm(db: &Connection, claim: &mut Claim) -> Result<Result<(), Stop>> {
    let task = &claim.task;
    let trial = info(claim);
    let check = || -> Result<Claim> {
        let entry = lookup(db, actor(claim), &task.id)?;
        if entry.status != "sending"
            || entry.started.as_ref() != Some(&task.updated_at)
            || entry.snapshot != trial.snapshot
            || entry.channel != task.channel_id
            || entry.source.as_ref() != Some(&trial.source)
        {
            return refuse(CHANGED);
        }
        // 首段已确实送达，后入队且没有发送痕迹的正式任务会按试发回执防重。
        // 仅凭库中旧编号不能放行，必须与本次发送已校验并落盘的首段一致。
        let continuing =
            claim.slot_taken && task.message_id.is_some_and(|id| id > 0 && entry.first == Some(id));
        build(db, actor(claim), &task.id, &trial.source, &task.channel_id, &trial.bot, continuing)
    };
    let live = match check() {
        Ok(live) if info(&live).snapshot == trial.snapshot => live,
        Err(error) if !error.is::<Refused>() => return Err(error),
        _ => return Ok(Err(Stop::Withdrawn("test_delivery_revoked"))),
    };
    if live.task.channel_retry_at.is_some_and(|until| until > clock::now())
        || (!claim.slot_taken && cooldown::wait_until(db, &live.task, true)?.is_some())
    {
        return Ok(Err(Stop::Withdrawn("trial_cooldown")));
    }
    claim.slot_taken = true;
    Ok(Ok(()))
}

pub(super) fn record(db: &Connection, claim: &mut Claim, receipts: &[Value]) -> Result<()> {
    let task = &claim.task;
    let first = receipts.iter().flat_map(|p| p["message_ids"].as_array()).flatten().find_map(Value::as_i64);
    // 即使发出后权限丢失，回执仍应保存。只允许原领取者写入，不改正式投递和人工结论。
    let changed = db.execute(
        "UPDATE test_deliveries SET telegram_message_id = ?3, receipt_parts = ?4
         WHERE id = ?1 AND started_at = ?2 AND status = 'sending' AND workspace_id = ?5
         AND channel_id = ?6 AND created_by_user_id = ?7 AND snapshot = ?8",
        params![
            task.id,
            task.updated_at,
            first,
            serde_json::to_string(receipts)?,
            task.workspace_id,
            task.channel_id,
            info(claim).user.id,
            info(claim).snapshot
        ],
    )?;
    anyhow::ensure!(changed == 1, "试发记录已变更");
    if receipts.len() == 1 && receipts[0]["complete"] == true {
        claim.task.message_id = first;
    }
    Ok(())
}

fn finish(db: &Connection, claim: &Claim, outcome: Outcome) -> Result<()> {
    let task = &claim.task;
    let sql = format!(
        "SELECT {EVIDENCE} FROM test_deliveries d
        WHERE d.id = ?1 AND d.status = 'sending' AND d.started_at = ?2"
    );
    let Some(evidence) = find(db, &sql, params![task.id, task.updated_at], |r| r.get::<_, bool>(0))? else {
        return Ok(());
    };
    let failure = if evidence { "uncertain" } else { "failed" };
    let (status, code) = match outcome {
        Outcome::Sent(warning) => ("sent", warning),
        Outcome::Uncertain(code) => ("uncertain", Some(code)),
        Outcome::Retry { code, after } => {
            if code == "telegram_429" {
                let delay = after.filter(|s| (1..=86_400).contains(s)).unwrap_or(60);
                cooldown::hold_channel(db, &task.channel_id, clock::now() + clock::seconds(delay))?;
            }
            (failure, Some(code))
        }
        Outcome::Failed { code, .. } => (failure, Some(code)),
        Outcome::Skipped(code) => (failure, Some(code.to_owned())),
        Outcome::Deferred => (failure, Some("trial_cooldown".into())),
    };
    let (status, code) = reconcile(status, code, evidence);
    db.execute(
        "UPDATE test_deliveries SET status = ?2, error_code = ?3, finished_at = ?4 WHERE id = ?1",
        params![task.id, status, code, clock::now_text()],
    )?;
    if status == "failed" && claim.slot_taken {
        cooldown::release(db, task)?;
    }
    log_action(db, actor(claim), &task.id, status)
}

pub(super) fn reclaim(db: &Connection, before: Stamp) -> Result<usize> {
    Ok(db.execute(
        "UPDATE test_deliveries SET status = 'uncertain', error_code = 'test_delivery_interrupted',
         finished_at = ?1 WHERE status = 'sending' AND (started_at IS NULL OR started_at <= ?2)",
        params![clock::now_text(), clock::text(before)],
    )?)
}

pub(crate) fn review(db: &Connection, actor: Actor, id: &str, sent: bool) -> Result<()> {
    let entry = lookup(db, actor, id)?;
    if entry.status != "uncertain" {
        return refuse("仅能核对状态不明的试发。");
    }
    if !sent && entry.evidence {
        return refuse("已有发送回执，不能标记为未发出，请到频道核对。");
    }
    let (status, action) = if sent { ("sent", "confirm_sent") } else { ("failed", "confirm_not_sent") };
    let sql = format!(
        "UPDATE test_deliveries AS d SET status = ?2, error_code = ?3 WHERE d.id = ?1
         AND (d.status = 'uncertain' OR (?4 AND d.status = 'failed' AND {EVIDENCE}))"
    );
    if db.execute(&sql, params![id, status, format!("trial_{action}"), sent])? != 1 {
        return refuse("试发记录已变化，请重新核对。");
    }
    if !sent {
        db.execute(
            "DELETE FROM forward_cooldowns WHERE subject = ?1 AND reserved_by IN (?2,?3)",
            params![format!("user:{}", actor.user.id), format!("post:{id}:1"), format!("trial:{id}")],
        )?;
    }
    log_action(db, actor, id, action)
}
