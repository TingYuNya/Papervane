//! 投递员：一次处理一个任务。
//!
//! 安全顺序不能打乱：
//! 1. 事务里核对并标为「处理中」，此后别处不会再领走它。
//! 2. 每次联网前重新核对权限和归属，并占用发送名额。
//! 3. 每收到一段回执立刻落盘，才发下一段。
//! 4. 只要有一丝可能已经发出，就标为「待核对」，由人判断，绝不自动重发。

#[path = "trial.rs"]
pub(crate) mod trial;

use std::{
    collections::{HashSet, VecDeque},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

use super::{
    capture::{self, Capture},
    compose::{self, Kind, Message, Payload},
    cooldown,
    media::{MediaError, MediaStore},
    task::Task,
};
use crate::{
    clock::{self, Stamp},
    store::{Store, StoredPost, audit, list},
    telegram::{Reason, Telegram, TelegramError, Upload},
};

const ABANDONED: &str = "worker_reclaimed_processing_task";

#[derive(Clone, Debug)]
pub struct Settings {
    pub bot_username: String,
    pub max_attempts: i64,
    pub retry_base_seconds: i64,
    /// 单个任务的总时限。
    pub timeout: Duration,
}

pub struct Worker {
    store: Arc<Store>,
    telegram: Arc<dyn Telegram>,
    media: Arc<dyn MediaStore>,
    settings: Settings,
    translator: Option<crate::translation::Translator>,
    capture: Option<Capture>,
    trials: Arc<tokio::sync::RwLock<()>>,
}

/// 下载好的附件。
struct Attachment {
    kind: Kind,
    upload: Upload,
}

/// 已领到手的任务。`updated_at` 变了就说明有人改过，这次领取作废。
struct Claim {
    task: Task,
    post: StoredPost,
    preferences: crate::preferences::Preferences,
    trial: Option<trial::TrialClaim>,
    slot_taken: bool,
}

enum Outcome {
    Sent(Option<String>),
    /// 确定没发出，稍后再试。
    Retry {
        code: String,
        after: Option<i64>,
    },
    /// 名额被占，已放回队列。
    Deferred,
    Failed {
        code: String,
        permission_lost: bool,
    },
    Skipped(&'static str),
    Uncertain(String),
}

/// 发送途中停下的原因。
enum Stop {
    Withdrawn(&'static str),
    Deferred,
    Telegram(TelegramError),
    BadReceipt,
    Internal,
}

impl From<anyhow::Error> for Stop {
    fn from(_: anyhow::Error) -> Self {
        Self::Internal
    }
}

impl Worker {
    pub fn new(
        store: Arc<Store>,
        telegram: Arc<dyn Telegram>,
        media: Arc<dyn MediaStore>,
        settings: Settings,
    ) -> Self {
        Self { store, telegram, media, settings, translator: None, capture: None, trials: Arc::default() }
    }

    /// 私聊轮询停下后不再产生新试发，此时独占锁会等已确认的任务完成落库。
    pub(crate) async fn drain_trials(&self) {
        drop(self.trials.write().await);
    }

    pub fn with_content_services(
        mut self,
        translator: Option<crate::translation::Translator>,
        capture: Option<Capture>,
    ) -> Self {
        self.translator = translator;
        self.capture = capture;
        self
    }

    /// 启动时调用。同一数据目录只允许一个进程，所以此刻「处理中」的都是上次中断留下的。
    pub fn recover(&self) -> Result<usize> {
        self.reclaim(clock::now())
    }

    /// 把某时刻之前就在「处理中」的任务转为待核对。绝不放回队列，对方可能已经收到。
    fn reclaim(&self, before: Stamp) -> Result<usize> {
        let count = self.store.write(|db| {
            trial::reclaim(db, before)?;
            Ok(db.execute(
                "UPDATE delivery_tasks SET status = 'uncertain', next_attempt_at = NULL, last_error_code = ?1,
                 updated_at = ?2 WHERE status = 'processing' AND updated_at <= ?3",
                [ABANDONED, &clock::now_text(), &clock::text(before)],
            )?)
        })?;
        if count > 0 {
            log::warn!("有 {count} 条任务在发送途中中断，已转为待核对");
        }
        Ok(count)
    }

    /// 当前到期的任务，早的在前。
    pub fn due(&self, limit: usize) -> Result<Vec<String>> {
        // 结果没能写进数据文件的任务会停在「处理中」，远超时限后按中断处理。
        self.reclaim(clock::now() - self.settings.timeout * 3)?;
        self.store.read(|db| {
            let sql = "SELECT id FROM delivery_tasks WHERE status = 'queued'
                       AND (next_attempt_at IS NULL OR next_attempt_at <= ?1) ORDER BY created_at, id LIMIT ?2";
            list(db, sql, params![clock::now_text(), limit as i64], |row| row.get(0))
        })
    }

    /// 处理一条。出错不影响后面的，领取失败时事务已回滚，任务仍在队列里。
    pub async fn attempt(&self, id: &str) {
        if self.process(id).await.is_err() {
            log::error!("任务 {id} 保存进度失败，请检查数据文件和磁盘空间");
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
    }

    /// 把当前到期的任务依次处理一遍。
    pub async fn run_due(&self, limit: usize) -> Result<()> {
        for id in self.due(limit)? {
            self.attempt(&id).await;
        }
        Ok(())
    }

    /// 距离下一个定时任务还有多久。
    pub fn next_due(&self) -> Result<Option<Stamp>> {
        self.store.read(|db| {
            let sql = "SELECT min(coalesce(next_attempt_at, created_at)) FROM delivery_tasks WHERE status = 'queued'";
            let next: Option<String> = db.query_row(sql, [], |row| row.get(0))?;
            Ok(next.as_deref().and_then(clock::parse))
        })
    }

    async fn process(&self, id: &str) -> Result<()> {
        let Some(mut claim) = self.store.write(|db| claim(db, id))? else { return Ok(()) };
        // 请求一旦交给网络就竖起这面旗，直到有了明确答复。超时时据此判断能否排除「已发出」。
        let in_flight = AtomicBool::new(false);
        let work = self.deliver(&mut claim, &in_flight);
        let outcome = match tokio::time::timeout(self.settings.timeout, work).await {
            Ok(outcome) => outcome,
            Err(_) if in_flight.load(Ordering::SeqCst) => {
                Outcome::Uncertain("delivery_timeout_uncertain".into())
            }
            // 还没开始发，已下载的附件留在缓存里，下次接着来。
            Err(_) => Outcome::Retry { code: "delivery_preflight_timeout".into(), after: None },
        };
        let notices = self.store.write(|db| self.finish(db, &claim, outcome))?;
        // 收件人列表可能很长或已经变化。通知共用一个时间预算，不占下个任务的投递时限。
        let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
        for (telegram_id, text) in notices {
            if !crate::patrol::may_notify(&self.store, &claim.task.channel_id, None, telegram_id)? {
                continue;
            }
            let params = json!({"chat_id": telegram_id, "text": text, "protect_content": true});
            let call = self.telegram.call("sendMessage", params, Vec::new());
            match tokio::time::timeout_at(deadline, call).await {
                Ok(Ok(_)) => {}
                Ok(Err(_)) => log::warn!("频道权限提醒未能送达"),
                Err(_) => {
                    log::warn!("频道权限提醒超时，已停止本轮提醒");
                    break;
                }
            }
        }
        Ok(())
    }

    async fn deliver(&self, claim: &mut Claim, in_flight: &AtomicBool) -> Outcome {
        let (mut attachments, mut warning) = match self.prepare_media(claim).await {
            Ok(ready) => ready,
            Err(error) if error.retryable && claim.task.attempt < self.settings.max_attempts => {
                return Outcome::Retry { code: error.code.into(), after: None };
            }
            // 附件实在拿不到就只发文字和原帖链接。
            Err(error) => (Vec::new(), Some(format!("{}_fallback", error.code))),
        };
        let mut payload = self.trial_payload(claim);
        if claim.trial.is_none() && !claim.post.restricted {
            if let Some(renderer) = &self.capture
                && claim.task.attach_media
                && attachments.is_empty()
                && capture::eligible(&claim.post)
            {
                let required = self.store.read(|db| {
                    crate::store::exists(
                        db,
                        "SELECT 1 FROM x_posts WHERE id = ?1 AND capture_required",
                        [&claim.post.id],
                    )
                });
                let Ok(required) = required else { return Outcome::Skipped("capture_unavailable") };
                if required || capture::needed(&claim.post) {
                    if let Err(stop) = self.check_scope(claim) {
                        return explain(stop);
                    }
                    match renderer.capture(&payload.post_url).await {
                        Ok(upload) => {
                            attachments.push(Attachment { kind: Kind::Photo, upload });
                            warning = Some("capture_sent".to_owned());
                        }
                        Err("capture_busy") if claim.task.attempt < self.settings.max_attempts => {
                            return Outcome::Retry { code: "capture_busy".to_owned(), after: Some(3) };
                        }
                        Err(code) => return Outcome::Skipped(code),
                    }
                }
            }
            if claim.preferences.translate {
                let source =
                    crate::source::content::without_media_links(&claim.post.text, &claim.post.short_urls);
                if !source.trim().is_empty() {
                    if let Err(stop) = self.check_scope(claim) {
                        return explain(stop);
                    }
                    let translated = match &self.translator {
                        Some(service) => service.translate(&source).await,
                        None => None,
                    };
                    match translated {
                        Some(text) if text != source.trim() => {
                            payload.text.push_str("\n\n译文\n");
                            payload.text.push_str(&text);
                        }
                        Some(_) => {}
                        None => {
                            log::warn!("任务 {} 未能翻译，保留原文", claim.task.id);
                            warning.get_or_insert_with(|| "translation_unavailable".to_owned());
                        }
                    }
                }
            }
        }
        match self.send(claim, payload, attachments, in_flight, &mut warning).await {
            Ok(()) => Outcome::Sent(warning),
            Err(stop) => explain(stop),
        }
    }

    /// 向可选服务提供内容前重查授权，实际发送前再核对并占用冷却名额。
    fn check_scope(&self, claim: &Claim) -> Result<(), Stop> {
        self.store.read(|db| Ok(current_task(db, claim)?.map(|_| ()))).map_err(Stop::from)?
    }

    fn trial_payload(&self, claim: &Claim) -> Payload {
        let task = &claim.task;
        let author = (task.source_name.as_str(), task.source_username.as_str());
        let mut payload = Payload::new(&claim.post, author, task.post_url());
        payload.chat_id = task.chat_id;
        payload.bot_username = self.settings.bot_username.clone();
        payload.text_first = task.text_first;
        payload.text = claim.preferences.render(&payload.text, &task.source_name);
        payload
    }

    async fn prepare_media(&self, claim: &Claim) -> Result<(Vec<Attachment>, Option<String>), MediaError> {
        if !claim.task.attach_media {
            return Ok((Vec::new(), None));
        }
        let mut ready = Vec::new();
        let mut failure = None;
        for item in &claim.post.media {
            let kind = Kind::from_stored(&item.kind);
            let result = match &item.url {
                None => Err(MediaError { code: "media_url_invalid", retryable: false }),
                Some(_) if kind == Kind::Photo && oversized(item.width, item.height) => {
                    Err(MediaError { code: "media_size_invalid", retryable: false })
                }
                Some(url) => self.media.prepare(url, kind).await,
            };
            match result {
                Ok(upload) => ready.push(Attachment { kind, upload }),
                Err(error) => {
                    log::warn!("任务 {} 有附件不可用，原因 {}", claim.task.id, error.code);
                    if error.retryable && claim.task.attempt < self.settings.max_attempts {
                        return Err(error);
                    }
                    failure = Some(error);
                }
            }
        }
        match failure {
            Some(error) if ready.is_empty() => Err(error),
            Some(_) => Ok((ready, Some("media_partial_fallback".into()))),
            None => Ok((ready, None)),
        }
    }

    async fn send(
        &self,
        claim: &mut Claim,
        mut payload: Payload,
        mut files: Vec<Attachment>,
        in_flight: &AtomicBool,
        warning: &mut Option<String>,
    ) -> Result<(), Stop> {
        payload.media = files.iter().map(|file| file.kind).collect();
        let mut pending: VecDeque<Message> = compose::plan(&payload).into();
        let mut receipts: Vec<Value> = Vec::new();
        let mut seen = HashSet::new();
        let (mut media_sent, mut media_rejected) = (false, false);
        while let Some(message) = pending.pop_front() {
            trial::recheck(self, claim).await?;
            self.store.write(|db| confirm(db, claim)).map_err(Stop::from)??;
            let is_media = !message.media.is_empty();
            let uploads = files[message.media.clone()].iter().enumerate();
            let uploads = uploads.map(|(place, file)| Upload {
                field: compose::field(&message, place, file.kind),
                ..file.upload.clone()
            });
            let uploads = uploads.collect();
            in_flight.store(true, Ordering::SeqCst);
            let reply = self.telegram.call(message.method, message.params, uploads).await;
            match reply {
                Ok(result) => {
                    let part = receipt(message.method, message.expected, payload.chat_id, &result, &mut seen);
                    let complete = part["complete"] == true;
                    receipts.push(part);
                    // 这里到落盘之间没有等待点，不会被超时打断。
                    self.store.write(|db| record(db, claim, &receipts))?;
                    if !complete {
                        return Err(Stop::BadReceipt);
                    }
                    media_sent |= is_media;
                }
                Err(TelegramError::Rejected { code: 400 | 413, reason, .. })
                    if is_media && reason != Reason::Permission =>
                {
                    if warning.as_deref() == Some("capture_sent") {
                        return Err(Stop::Withdrawn("capture_rejected"));
                    }
                    // Telegram 明确不收这组附件，频道里没有它，可以放心换成文字。
                    media_rejected = true;
                    if receipts.is_empty() {
                        // 后面还没试过的附件继续带上。
                        files.drain(..message.media.end);
                        payload.media = files.iter().map(|file| file.kind).collect();
                        pending = compose::plan(&payload).into();
                    }
                }
                Err(error) => {
                    if !matches!(error, TelegramError::Unknown { .. }) {
                        in_flight.store(false, Ordering::SeqCst);
                    }
                    return Err(Stop::Telegram(error));
                }
            }
            in_flight.store(false, Ordering::SeqCst);
        }
        if media_rejected {
            *warning = Some(
                if media_sent { "media_partial_fallback" } else { "telegram_media_fallback" }.to_owned(),
            );
        }
        Ok(())
    }

    /// 写下最终结果。返回需要私聊通知的人和内容。
    fn finish(&self, db: &Connection, claim: &Claim, outcome: Outcome) -> Result<Vec<(i64, String)>> {
        if matches!(outcome, Outcome::Deferred) {
            return Ok(Vec::new());
        }
        let Some(task) = owned(db, claim)? else {
            log::warn!("任务 {} 已被人工处理，本次结果不再覆盖", claim.task.id);
            return Ok(Vec::new());
        };
        let evidence = task.has_evidence();
        if matches!(outcome, Outcome::Skipped("delivery_trial_sending")) && !evidence {
            return wait_for_trial(db, task, claim.slot_taken).map(|_| Vec::new());
        }
        let mut notices = Vec::new();
        let mut next: Option<Stamp> = None;
        let mut sent_at = None;
        let (status, code) = match outcome {
            Outcome::Sent(warning) => {
                sent_at = Some(clock::now_text());
                ("sent", warning)
            }
            Outcome::Retry { code, after } => {
                let backoff = self.settings.retry_base_seconds << (task.attempt - 1).clamp(0, 12);
                let due = clock::now() + clock::seconds(after.unwrap_or(backoff.min(3600)));
                if code == "telegram_429" {
                    cooldown::hold_channel(db, &task.channel_id, due)?;
                }
                if evidence {
                    ("uncertain", Some("delivery_result_uncertain".into()))
                } else if task.attempt >= self.settings.max_attempts {
                    ("failed", Some(code))
                } else {
                    next = Some(due);
                    ("queued", Some(code))
                }
            }
            Outcome::Uncertain(code) => ("uncertain", Some(code)),
            Outcome::Skipped(_) if evidence => ("uncertain", Some("delivery_result_uncertain".into())),
            Outcome::Skipped(code) => ("skipped", Some(code.to_owned())),
            Outcome::Failed { code, permission_lost } => {
                if permission_lost {
                    notices = mark_permission_lost(db, &task.channel_id)?;
                }
                (if evidence { "uncertain" } else { "failed" }, Some(code))
            }
            Outcome::Deferred => unreachable!("上面已经返回"),
        };
        db.execute(
            "UPDATE delivery_tasks SET status = ?2, last_error_code = ?3, next_attempt_at = ?4,
             sent_at = coalesce(?5, sent_at), updated_at = ?6 WHERE id = ?1",
            params![task.id, status, code, next.map(clock::text), sent_at, clock::now_text()],
        )?;
        // 确定没发出的，把 5 分钟名额还回去。结果不明的不还，按已发处理。
        if claim.slot_taken && matches!(status, "queued" | "failed" | "skipped") {
            cooldown::release(db, &claim.task)?;
        }
        if status != "sent" {
            log::warn!("任务 {} 结果为 {status}，原因 {}", task.id, code.as_deref().unwrap_or("无"));
        }
        Ok(notices)
    }
}

/// 领取任务。不能发的当场给出结论，返回空。
fn claim(db: &Connection, id: &str) -> Result<Option<Claim>> {
    let Some(mut task) = Task::load(db, id)?.filter(|task| task.status == "queued") else { return Ok(None) };
    let now = clock::now();
    if task.next_attempt_at.is_some_and(|at| at > now) {
        return Ok(None);
    }
    let settle = |status: &str, code: &str| {
        db.execute(
            "UPDATE delivery_tasks SET status = ?2, last_error_code = ?3, next_attempt_at = NULL, updated_at = ?4
             WHERE id = ?1",
            params![id, status, code, clock::now_text()],
        )
    };
    if task.has_evidence() {
        settle("uncertain", "delivery_result_uncertain")?;
        return Ok(None);
    }
    let Some(post) = StoredPost::get(db, &task.post_id)? else { return Ok(None) };
    if let Err(code) = task.eligibility(&post) {
        if code == "delivery_trial_sending" {
            wait_for_trial(db, task, false)?;
            return Ok(None);
        }
        settle("skipped", code)?;
        log::info!("任务 {id} 已跳过，原因 {code}");
        return Ok(None);
    }
    // 队列里的旧任务不能绕过用户后来关闭附件的选择。
    task.attach_media &= task.filters.is_some_and(|filters| filters.attach_media);
    let preferences = crate::preferences::load(db, task.rule_id.as_deref().unwrap_or_default())?;
    if !preferences.matches(&post.text) {
        settle("skipped", "delivery_rule_mismatch")?;
        return Ok(None);
    }
    if let Some(until) = cooldown::wait_until(db, &task, false)? {
        postpone(db, &task, until)?;
        return Ok(None);
    }
    task.attempt += 1;
    task.updated_at = clock::now_text();
    db.execute(
        "UPDATE delivery_tasks SET status = 'processing', attempt_count = ?2, last_error_code = NULL,
         next_attempt_at = NULL, updated_at = ?3 WHERE id = ?1",
        params![id, task.attempt, task.updated_at],
    )?;
    Ok(Some(Claim { task, post, preferences, trial: None, slot_taken: false }))
}

/// 试发可能在发出前取消。等其结论落库再决定，不能直接把正式任务标为已跳过。
fn wait_for_trial(db: &Connection, mut task: Task, reserved: bool) -> Result<()> {
    if reserved {
        cooldown::release(db, &task)?;
    }
    if task.status == "processing" {
        task.attempt -= 1;
    }
    defer(db, &task, clock::now() + clock::seconds(15), "delivery_trial_sending")
}

/// 放回队列等候。不算一次尝试。
fn postpone(db: &Connection, task: &Task, until: Stamp) -> Result<()> {
    let code = if task.channel_retry_at == Some(until) { "telegram_429" } else { "forward_cooldown" };
    defer(db, task, until, code)
}

fn defer(db: &Connection, task: &Task, until: Stamp, code: &str) -> Result<()> {
    db.execute(
        "UPDATE delivery_tasks SET status = 'queued', attempt_count = ?2, next_attempt_at = ?3,
         last_error_code = ?4, updated_at = ?5 WHERE id = ?1",
        params![task.id, task.attempt, clock::text(until), code, clock::now_text()],
    )?;
    Ok(())
}

/// 仍归本次领取所有才返回。人工核对或重试过的任务，迟到的结果不能覆盖。
fn owned(db: &Connection, claim: &Claim) -> Result<Option<Task>> {
    Ok(Task::load(db, &claim.task.id)?.filter(|task| {
        task.status == "processing"
            && task.attempt == claim.task.attempt
            && task.updated_at == claim.task.updated_at
    }))
}

/// 联网前最后一次核对。下载附件可能花了很久，期间规则、频道都可能变了。
fn confirm(db: &Connection, claim: &mut Claim) -> Result<Result<(), Stop>> {
    if claim.trial.is_some() {
        return trial::confirm(db, claim);
    }
    let task = match current_task(db, claim)? {
        Ok(task) => task,
        Err(stop) => return Ok(Err(stop)),
    };
    // 同帖可以共用一次用户冷却，但不能越过另一项任务刚触发的频道限流。
    if let Some(until) = task.channel_retry_at.filter(|until| *until > clock::now()) {
        if task.has_evidence() {
            return Ok(Err(Stop::Withdrawn("telegram_429")));
        }
        if claim.slot_taken {
            cooldown::release(db, &claim.task)?;
        }
        let mut task = task;
        task.attempt -= 1;
        postpone(db, &task, until)?;
        return Ok(Err(Stop::Deferred));
    }
    // 同一帖的后续分段，以及被拒附件后的文字补发，共用已占的名额。
    if task.message_id.is_some() || claim.slot_taken {
        return Ok(Ok(()));
    }
    if let Some(until) = cooldown::wait_until(db, &task, true)? {
        let mut task = task;
        task.attempt -= 1;
        postpone(db, &task, until)?;
        return Ok(Err(Stop::Deferred));
    }
    claim.slot_taken = true;
    Ok(Ok(()))
}

fn current_task(db: &Connection, claim: &Claim) -> Result<Result<Task, Stop>> {
    let withdrawn = Ok(Err(Stop::Withdrawn("delivery_scope_mismatch")));
    let Some(task) = owned(db, claim)? else { return withdrawn };
    let Some(post) = StoredPost::get(db, &task.post_id)? else { return withdrawn };
    if task.chat_id != claim.task.chat_id
        || task.disconnected_at != claim.task.disconnected_at
        || task.post_x_id != claim.task.post_x_id
        || task.source_username != claim.task.source_username
        || (claim.task.attach_media
            && (!task.attach_media || !task.filters.is_some_and(|filters| filters.attach_media)))
        || post.restricted != claim.post.restricted
    {
        return withdrawn;
    }
    if let Err(code) = task.eligibility(&post) {
        return Ok(Err(Stop::Withdrawn(code)));
    }
    let current = crate::preferences::load(db, task.rule_id.as_deref().unwrap_or_default())?;
    if !current.matches(&post.text) || current != claim.preferences {
        return Ok(Err(Stop::Withdrawn("delivery_rule_mismatch")));
    }
    Ok(Ok(task))
}

/// 回执落盘。
fn record(db: &Connection, claim: &mut Claim, receipts: &[Value]) -> Result<()> {
    if claim.trial.is_some() {
        return trial::record(db, claim, receipts);
    }
    let first =
        receipts.iter().flat_map(|part| part["message_ids"].as_array()).flatten().find_map(Value::as_i64);
    let now = clock::now_text();
    let changed = db.execute(
        "UPDATE delivery_tasks SET telegram_message_id = ?4, receipt_parts = ?5, updated_at = ?6
         WHERE id = ?1 AND status = 'processing' AND attempt_count = ?2 AND updated_at = ?3",
        params![
            claim.task.id,
            claim.task.attempt,
            claim.task.updated_at,
            first,
            serde_json::to_string(receipts)?,
            now
        ],
    )?;
    anyhow::ensure!(changed == 1, "任务已不属于本次领取");
    claim.task.updated_at = now;
    Ok(())
}

/// 从答复里取消息编号。缺号、串频道、重复都算不完整，但认得出的编号照样留作证据。
fn receipt(method: &str, expected: usize, chat_id: i64, result: &Value, seen: &mut HashSet<i64>) -> Value {
    let album = method == "sendMediaGroup";
    let entries = match result {
        Value::Array(items) if album => items.as_slice(),
        other => std::slice::from_ref(other),
    };
    let ids: Vec<Option<i64>> = entries
        .iter()
        .take(10)
        .map(|entry| {
            entry["message_id"]
                .as_i64()
                .filter(|id| *id > 0 && entry["chat"]["id"] == chat_id && seen.insert(*id))
        })
        .collect();
    let complete = result.is_array() == album && entries.len() == expected && ids.iter().all(Option::is_some);
    json!({"method": method, "expected": expected, "message_ids": ids, "complete": complete})
}

fn oversized(width: Option<i64>, height: Option<i64>) -> bool {
    let (Some(width), Some(height)) = (width, height) else { return false };
    width + height > 10_000 || width.max(height) > 20 * width.min(height)
}

fn explain(stop: Stop) -> Outcome {
    match stop {
        Stop::Deferred => Outcome::Deferred,
        Stop::Withdrawn(code) => Outcome::Skipped(code),
        // 回执异常或保存失败时，消息多半已经发出。
        Stop::BadReceipt | Stop::Internal => Outcome::Uncertain("delivery_result_uncertain".into()),
        Stop::Telegram(TelegramError::NotSent) => {
            Outcome::Retry { code: "telegram_unreachable".into(), after: None }
        }
        Stop::Telegram(TelegramError::Rejected { code: 429, retry_after, .. }) => {
            Outcome::Retry { code: "telegram_429".into(), after: retry_after }
        }
        Stop::Telegram(TelegramError::Rejected { code, reason, .. }) => Outcome::Failed {
            code: format!("telegram_{code}"),
            permission_lost: reason == Reason::Permission,
        },
        Stop::Telegram(TelegramError::Unknown { status: Some(status @ 500..) }) => {
            Outcome::Uncertain(format!("telegram_{status}"))
        }
        Stop::Telegram(TelegramError::Unknown { .. }) => {
            Outcome::Uncertain("telegram_network_uncertain".into())
        }
    }
}

/// 机器人失去发布权限：停用频道和相关规则，返回要通知的人。重复调用只通知一次。
pub fn mark_permission_lost(db: &Connection, channel_id: &str) -> Result<Vec<(i64, String)>> {
    let now = clock::now_text();
    let changed = db.execute(
        "UPDATE telegram_channels SET bot_can_post = 0, status = 'permission_lost',
         permission_lost_at = coalesce(permission_lost_at, ?2), updated_at = ?2
         WHERE id = ?1 AND status = 'active'",
        [channel_id, &now],
    )?;
    if changed == 0 {
        return Ok(Vec::new());
    }
    let sql = "SELECT u.telegram_id FROM channel_authorizations a JOIN telegram_users u ON u.id = a.telegram_user_id
               JOIN telegram_channels c ON c.id = a.channel_id
               WHERE a.channel_id = ?1 AND a.verification_status = 'verified' AND u.telegram_id > 0
               AND (coalesce(c.alert_recipient_user_ids, 'null') = 'null'
                    OR u.id IN (SELECT value FROM json_each(c.alert_recipient_user_ids)))";
    let people: Vec<i64> = list(db, sql, [channel_id], |row| row.get(0))?;
    db.execute(
        "UPDATE channel_authorizations SET verification_status = 'permission_lost', last_checked_at = ?2
         WHERE channel_id = ?1",
        [channel_id, &now],
    )?;
    db.execute(
        "UPDATE subscriptions SET status = 'paused', updated_at = ?2 WHERE channel_id = ?1 AND status = 'active'",
        [channel_id, &now],
    )?;
    let (title, workspace): (String, String) = db.query_row(
        "SELECT title, workspace_id FROM telegram_channels WHERE id = ?1",
        [channel_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    audit(db, "channel.permission_lost", None, Some(&workspace), ("telegram_channel", channel_id))?;
    let text = format!(
        "机器人在「{title}」的发布权限已丢失，相关规则已暂停。\n请在频道管理里恢复「发布消息」权限，再到「频道」重新绑定。"
    );
    Ok(people.into_iter().map(|id| (id, text.clone())).collect())
}
