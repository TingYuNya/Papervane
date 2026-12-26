//! 采集员：定时读取有人订阅的 X 账号，把新帖交给入库模块。
//!
//! 每个关注关系各有一个「读到哪了」的位置。只有确认中间没有缺口，位置才会前移，
//! 所以断网、限流或重启之后会从旧位置补读，重复的帖子由入库模块去重。

mod ingest;

use std::{
    collections::{HashMap, HashSet},
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use anyhow::Result;
use futures_util::{StreamExt, stream};
use rusqlite::{Connection, params};
use tokio::time::Instant;

use crate::{
    clock::{self, Stamp},
    rules,
    source::{
        PostSource, Query, RawPost, SourceError, XUser, chain::OUTAGE, content, feed_identity, id_number,
    },
    store::{self, Store, exists, find, list},
};

const PAGES_PER_ROUND: usize = 3;
const CONCURRENCY: usize = 4;
/// 要留够逐个试备用来源的时间。
const SOURCE_TIMEOUT: Duration = Duration::from_secs(150);

const IDENTITY_RETRY: Duration = Duration::from_secs(600);
const NORMAL: Duration = Duration::from_secs(60);

#[derive(Clone, Copy)]
struct Schedule {
    base: Duration,
    floor: Duration,
}

struct Activity {
    /// 最近一次读到新帖的时间，未读到过则从首次正常采集起算。
    since: Instant,
    posted: bool,
    next: Instant,
}

impl Activity {
    fn update(&mut self, schedule: Schedule, posted: bool, issue: Option<&str>) {
        let now = Instant::now();
        if posted {
            self.since = now;
            self.posted = true;
        }
        let quiet = (now - self.since).as_secs();
        let delay = match issue {
            // 还有续页时优先补齐。来源不完整或保存失败时不把它当作账号冷清。
            Some("backfill") => schedule.floor,
            Some(_) => schedule.base,
            None => match quiet {
                0..300 if self.posted => schedule.floor,
                900..3600 => schedule.base.max(Duration::from_secs(180)),
                3600..21600 => schedule.base.max(Duration::from_secs(300)),
                21600.. => schedule.base.max(Duration::from_secs(600)),
                _ => schedule.base,
            },
        };
        self.next = now + delay;
    }
}

#[derive(Default)]
struct Observation {
    created: usize,
    posted: bool,
}

/// 正常工作的关注关系：有启用中的规则，且频道能发帖。
const ACTIVE_LINKS: &str = "FROM workspace_x_sources l JOIN x_sources s ON s.id = l.x_source_id
    JOIN subscriptions r ON r.workspace_id = l.workspace_id AND r.x_source_id = s.id
    JOIN telegram_channels c ON c.id = r.channel_id AND c.workspace_id = r.workspace_id
    WHERE s.status = 'active' AND s.x_user_id IS NOT NULL AND l.status = 'enabled'
    AND r.status = 'active' AND c.status = 'active' AND c.bot_can_post";

#[derive(Clone, Debug, PartialEq)]
struct Link {
    id: String,
    since: Option<String>,
    start: Stamp,
}

#[derive(Clone, Debug, PartialEq)]
struct Plan {
    source_id: String,
    user_id: String,
    username: String,
    /// 从哪个帖号之后读起。没有时按 `start` 时间读。
    since: Option<String>,
    start: Option<Stamp>,
    links: Vec<Link>,
}

/// 一轮没翻完的历史，下一轮接着翻。只在内存里，重启后从已保存的位置重来。
#[derive(Clone)]
struct Continuation {
    plan: Plan,
    cursor: String,
    newest: Option<String>,
    eligible: HashSet<String>,
    pages: usize,
    /// 前面任何一页有缺口，即使最后一页完整，也不能前移读取位置。
    truncated: bool,
    partial: bool,
    /// 来源暂时只给了编号、没有正文和附件。其他页或此前的采集可能已经保存了内容。
    empty_posts: HashSet<String>,
}

#[derive(Default)]
struct SourceState {
    wait_until: Option<Instant>,
    activity: Option<Activity>,
    pending: Option<Continuation>,
    username: String,
    /// 连续失败的次数、原因和开始时间，成功一次就清零。
    strikes: u32,
    since: Option<Instant>,
    trouble: Option<Stuck>,
    /// 眼下仍需要读取。取消关注后不再提醒。
    wanted: bool,
}

/// 账号持续读不到的原因。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Stuck {
    /// 接口故障，与账号无关。
    Unreadable,
    /// 反复核对都查不到，可能改名或注销了。
    Missing,
    /// 受保护或已停用。
    Denied,
}

pub struct Collector {
    store: Arc<Store>,
    source: Arc<dyn PostSource>,
    gap: Duration,
    schedule: Option<Schedule>,
    states: Mutex<HashMap<String, SourceState>>,
    identity_cursor: Mutex<String>,
}

impl Collector {
    pub fn new(store: Arc<Store>, source: Arc<dyn PostSource>, gap: Duration) -> Self {
        Self {
            store,
            source,
            gap,
            schedule: None,
            states: Mutex::default(),
            identity_cursor: Mutex::default(),
        }
    }

    /// 默认间隔可在活跃时缩到 30 秒。手动传入的其他间隔一律作为下限。
    #[must_use]
    pub fn with_adaptive_interval(mut self, base: Duration) -> Self {
        let floor = if base == NORMAL { base / 2 } else { base };
        self.schedule = Some(Schedule { base, floor });
        self
    }

    /// 有付费来源或显式配置时，只降低冷清账号的读取频率。
    #[must_use]
    pub fn with_adaptive_interval_floor(mut self, base: Duration) -> Self {
        self.schedule = Some(Schedule { base, floor: base });
        self
    }

    pub fn tick_interval(&self) -> Duration {
        self.schedule.map_or(NORMAL, |schedule| schedule.floor)
    }

    fn states(&self) -> MutexGuard<'_, HashMap<String, SourceState>> {
        self.states.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn resting(&self, source_id: &str) -> bool {
        let now = Instant::now();
        self.states().get(source_id).is_some_and(|state| {
            state.wait_until.is_some_and(|until| now < until)
                || state.activity.as_ref().is_some_and(|activity| now < activity.next)
        })
    }

    /// 完整跑一轮，返回新建的任务数。
    pub async fn run_once(&self) -> Result<usize> {
        // 已有线路优先入队。新账号的补核实或 RSS 身份升级可能连续访问多个来源，
        // 不能让它们挡住本轮已经可以转发的帖子。
        let plans = self.store.read(load_plans)?;
        {
            let mut states = self.states();
            for state in states.values_mut() {
                state.wanted = false;
            }
            for plan in &plans {
                let state = states.entry(plan.source_id.clone()).or_default();
                if state.username != plan.username {
                    *state = SourceState { username: plan.username.clone(), ..Default::default() };
                }
                state.wanted = true;
            }
        }
        let ready = plans.into_iter().filter(|plan| !self.resting(&plan.source_id)).enumerate();
        // 最多同时读 4 个账号，且错开起步，免得给公开接口添乱。
        let created = stream::iter(ready)
            .then(|(index, plan)| async move {
                if index > 0 {
                    tokio::time::sleep(self.gap).await;
                }
                plan
            })
            .map(|plan| self.collect(plan))
            .buffer_unordered(CONCURRENCY)
            .inspect(|count| {
                store::Pulse::beat(&self.store.pulse.collector);
                if *count > 0 {
                    self.store.work.notify_one();
                }
            })
            .fold(0, |total, count| async move { total + count })
            .await;
        let waiting = self.refresh_identities().await?;
        self.states().retain(|id, state| {
            state.wanted |= waiting.contains(id);
            state.wanted || state.wait_until.is_some_and(|until| Instant::now() < until)
        });
        Ok(created)
    }

    async fn collect(&self, plan: Plan) -> usize {
        let mut observed = Observation::default();
        let work = self.read_timeline(&plan, &mut observed);
        let issue = match tokio::time::timeout(SOURCE_TIMEOUT, work).await {
            Ok(Ok(issue)) => {
                if let Some(state) = self.states().get_mut(&plan.source_id) {
                    state.trouble = None;
                    state.wait_until = None;
                    state.strikes = 0;
                    state.since = None;
                    if let Some(schedule) = self.schedule {
                        let now = Instant::now();
                        let activity =
                            state.activity.get_or_insert(Activity { since: now, posted: false, next: now });
                        activity.update(schedule, observed.posted, issue);
                    }
                }
                issue
            }
            Ok(Err(error)) => Some(self.back_off(&plan.source_id, &plan.username, &error)),
            Err(_) => Some(self.back_off(&plan.source_id, &plan.username, &SourceError::Network)),
        };
        if self.store.write(|db| save_health(db, &plan, issue)).is_err() {
            log::error!("账号 {} 的采集状态没有保存成功", plan.source_id);
        }
        observed.created
    }

    /// 记下失败并决定歇多久，返回要展示给用户的状况。
    fn back_off(&self, source_id: &str, username: &str, error: &SourceError) -> &'static str {
        log::warn!("账号 {source_id} 暂时读取失败，类型 {error:?}");
        let mut states = self.states();
        let state = states.entry(source_id.to_owned()).or_default();
        username.clone_into(&mut state.username);
        state.wanted = true;
        let trouble = match error {
            SourceError::NotFound => Stuck::Missing,
            SourceError::Denied => Stuck::Denied,
            _ => Stuck::Unreadable,
        };
        // 不同原因分别核实。两次断网后第一次查不到账号，仍只能算一次。
        if state.trouble != Some(trouble) {
            state.strikes = 0;
            state.since = None;
        }
        state.strikes = (state.strikes + 1).min(32);
        state.since.get_or_insert_with(Instant::now);
        let strikes = state.strikes;
        // 一次比一次久。加一点随机，免得所有账号挤在同一刻重试。
        let growing = |base: u64, from: u32, most: u64| {
            let seconds = (base << strikes.saturating_sub(from).min(10)).min(most);
            Duration::from_secs_f64(seconds as f64 * rand::random_range(0.85..1.0))
        };
        let (wait, issue) = match error {
            SourceError::RateLimited(after) => {
                let asked = after.map(|seconds| Duration::from_secs(seconds.clamp(1, 86_400) as u64));
                (asked.unwrap_or_else(|| growing(30, 1, 300)), "rate_limited")
            }
            SourceError::NotFound if strikes >= 3 => (growing(300, 1, 1800), "account_missing"),
            SourceError::NotFound => (growing(300, 1, 1800), "source_unavailable"),
            SourceError::Denied => (growing(300, 1, 1800), "account_denied"),
            SourceError::Network | SourceError::Invalid | SourceError::Unauthorized => {
                // 偶发故障很常见，前两次下轮照常再试。
                let wait = if strikes < 3 { Duration::ZERO } else { growing(60, 3, 300) };
                (wait, "source_unavailable")
            }
        };
        // 只有明确限流时继续保留续读凭据，其他错误下轮从安全位置重读。
        if !matches!(error, SourceError::RateLimited(_)) {
            state.pending = None;
        }
        state.trouble = Some(trouble);
        state.activity = None;
        let wait = self.schedule.map_or(wait, |schedule| wait.max(schedule.floor));
        state.wait_until = (!wait.is_zero()).then(|| Instant::now() + wait);
        issue
    }

    /// 持续读不到的账号，供提醒管理员用。
    pub fn stuck(&self) -> Vec<(String, Stuck)> {
        let lasting = |state: &&SourceState| {
            state.wanted && state.strikes >= 3 && state.since.is_some_and(|since| since.elapsed() >= OUTAGE)
        };
        let states = self.states();
        let stuck = states.values().filter(lasting);
        stuck.filter_map(|state| Some((state.username.clone(), state.trouble?))).collect()
    }

    /// 仍在关注的账号和最近一次读取是否成功。原因变化、停用和取消关注都不算恢复。
    pub(crate) fn watched(&self) -> HashMap<String, bool> {
        self.states()
            .values()
            .filter(|state| state.wanted)
            .map(|state| (state.username.clone(), state.trouble.is_none()))
            .collect()
    }

    /// 返回要展示给用户的采集状况，空表示一切正常。
    async fn read_timeline(
        &self,
        plan: &Plan,
        observed: &mut Observation,
    ) -> Result<Option<&'static str>, SourceError> {
        // 规则或关注有变动，旧的续读进度就不再适用。
        let pending = self.states().get_mut(&plan.source_id).and_then(|state| state.pending.take());
        let mut progress = pending.filter(|pending| pending.plan == *plan).unwrap_or_else(|| Continuation {
            plan: plan.clone(),
            cursor: String::new(),
            newest: None,
            eligible: plan.links.iter().map(|link| link.id.clone()).collect(),
            pages: 0,
            truncated: false,
            partial: false,
            empty_posts: HashSet::new(),
        });

        let mut posts: Vec<RawPost> = Vec::new();
        let mut failure = None;
        for _ in 0..PAGES_PER_ROUND {
            // 中途失去资格的关注关系不能享用这次的进度，要从自己的位置重读。
            let active =
                self.store.read(|db| active_links(db, &plan.source_id)).map_err(|_| SourceError::Network)?;
            progress.eligible.retain(|id| active.contains(id));
            if progress.eligible.is_empty() {
                return Ok(None);
            }
            let query = Query {
                user_id: plan.user_id.clone(),
                username: plan.username.clone(),
                since_id: plan.since.clone(),
                start: plan.start,
                cursor: (!progress.cursor.is_empty()).then(|| progress.cursor.clone()),
            };
            match self.source.timeline(&query).await {
                Ok(page) => {
                    posts.extend(page.posts);
                    progress.truncated |= page.truncated;
                    progress.partial |= page.partial;
                    progress.pages += 1;
                    progress.cursor = page.next.unwrap_or_default();
                    if progress.cursor.is_empty() {
                        break;
                    }
                    if progress.pages >= 256 {
                        (progress.truncated, progress.cursor) = (true, String::new());
                        break;
                    }
                }
                // 已读到的页先存下来，下轮从断开的地方继续。
                Err(error) if !posts.is_empty() || !progress.cursor.is_empty() => {
                    failure = Some(error);
                    break;
                }
                Err(error) => return Err(error),
            }
        }

        let (count, newest, storage_ok) = self.save_posts(plan, &mut progress, posts);
        observed.created += count;
        // 按账号自身的发帖活动分级。即使这条帖子被某条规则过滤，也算有新帖。
        observed.posted = count > 0
            || (!progress.partial
                && !progress.truncated
                && newest.as_deref().and_then(id_number) > plan.since.as_deref().and_then(id_number));
        let more = !progress.cursor.is_empty();
        if storage_ok {
            progress.newest = newer(progress.newest.take(), newest);
        }
        if !storage_ok {
            return Ok(Some("storage_error"));
        }
        if !more && !progress.empty_posts.is_empty() {
            let missing = self.store.read(|db| {
                for id in &progress.empty_posts {
                    if !exists(db, "SELECT 1 FROM x_posts WHERE x_post_id = ?1", [id])? {
                        return Ok(true);
                    }
                }
                Ok(false)
            });
            match missing {
                Ok(gap) => progress.truncated |= gap,
                Err(_) => return Ok(Some("storage_error")),
            }
        }
        let (truncated, partial) = (progress.truncated, progress.partial);
        if more {
            self.states().entry(plan.source_id.clone()).or_default().pending = Some(progress);
        } else if !truncated && !partial {
            let position = progress.newest.or_else(|| plan.since.clone());
            if let Some(position) = position
                && self.store.write(|db| advance(db, plan, &progress.eligible, &position)).is_err()
            {
                return Ok(Some("storage_error"));
            }
        }
        match failure {
            Some(error) => Err(error),
            None if more => Ok(Some("backfill")),
            None if partial => Ok(Some("backup_source")),
            None if truncated => Ok(Some("history_gap")),
            None => Ok(None),
        }
    }

    /// 从旧到新逐条入库。某条存失败时，读取位置停在它之前。
    fn save_posts(
        &self,
        plan: &Plan,
        progress: &mut Continuation,
        mut posts: Vec<RawPost>,
    ) -> (usize, Option<String>, bool) {
        posts.sort_by_key(|post| id_number(&post.id));
        let (mut created, mut newest, mut ok) = (0, None, true);
        let Ok(limited) = self.store.read(rules::over_limit) else { return (0, None, false) };
        for post in posts {
            let number = id_number(&post.id);
            let links: HashSet<String> = plan
                .links
                .iter()
                .filter(|link| progress.eligible.contains(&link.id))
                .filter(|link| {
                    let since = link.since.as_deref().and_then(id_number);
                    post.uses_original_id || since.is_none() || number > since
                })
                .map(|link| link.id.clone())
                .collect();
            if !links.is_empty() {
                let content = content::normalize(&post);
                let origin = ingest::Origin {
                    source_id: &plan.source_id,
                    author_id: &plan.user_id,
                    links: &links,
                    limited: &limited,
                };
                match self.store.write(|db| ingest::persist(db, &origin, &post, &content)) {
                    Ok(Some(count)) => created += count,
                    Ok(None)
                        if content.text.is_empty()
                            && content.media.is_empty()
                            && number.is_some()
                            && !post.uses_original_id
                            && post.author.as_ref().is_none_or(|author| {
                                author.eq_ignore_ascii_case(&plan.username) || *author == plan.user_id
                            }) =>
                    {
                        progress.empty_posts.insert(post.id.clone());
                    }
                    Ok(None) => log::warn!("账号 {} 有一条帖子无法辨认，已跳过", plan.source_id),
                    Err(_) => {
                        log::error!("账号 {} 有一条帖子保存失败，下轮重试", plan.source_id);
                        ok = false;
                    }
                }
            }
            // 原帖号不代表转发发生的时间，不能当作读取位置。
            if ok && !post.uses_original_id {
                newest = newer(newest, Some(post.id));
            }
        }
        (created, newest, ok)
    }

    /// 待核实账号和只有 RSS 用户名的账号共用一轮查询预算。
    /// 下一轮从上次核实的编号之后开始，避免慢账号一直挤掉后面的账号。
    async fn refresh_identities(&self) -> Result<HashSet<String>> {
        let after = self.identity_cursor.lock().unwrap_or_else(PoisonError::into_inner).clone();
        let sql = "SELECT DISTINCT s.id, s.username, s.status = 'pending_verification'
                   FROM x_sources s JOIN workspace_x_sources l ON l.x_source_id = s.id AND l.status = 'enabled'
                   WHERE s.status = 'pending_verification' OR (s.status = 'active' AND s.x_user_id LIKE 'rss:%')
                   ORDER BY s.id <= ?1, s.id";
        let jobs: Vec<(String, String, bool)> = self
            .store
            .read(|db| list(db, sql, [after], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?))))?;
        let mut waiting = jobs.iter().filter(|job| job.2).map(|job| job.0.clone()).collect::<HashSet<_>>();
        let deadline = Instant::now() + SOURCE_TIMEOUT;
        let mut attempted = false;
        for (id, username, pending) in jobs {
            let key = if pending { id.clone() } else { format!("identity:{id}") };
            if self.states().get(&key).is_some_and(|state| state.username != username) {
                self.states().remove(&key);
            }
            if self.resting(&key) {
                continue;
            }
            if Instant::now() >= deadline {
                break;
            }
            let answer = tokio::time::timeout_at(deadline, self.source.lookup(&username)).await;
            store::Pulse::beat(&self.store.pulse.collector);
            let answer = match answer {
                Ok(answer) => answer,
                // 只用到上个账号剩下的时间，不算本账号失败。保留游标，下一轮从这里开始。
                Err(_) if attempted => break,
                Err(_) => {
                    log::warn!("账号 {id} 补核实超时，已结束本轮查询");
                    Err(SourceError::Network)
                }
            };
            attempted = true;
            *self.identity_cursor.lock().unwrap_or_else(PoisonError::into_inner) = id.clone();
            let failure = match answer {
                Ok(user) if pending || !feed_identity(&user.id) => {
                    if self.store.write(|db| apply_user(db, &id, &user)).is_ok() {
                        let mut states = self.states();
                        states.remove(&key);
                        // RSS 占位编号查不到时，下一轮可用新编号再读。来源限流和访问限制照旧，
                        // 恢复提醒仍以真正读到时间线为准。
                        if !pending
                            && let Some(state) = states.get_mut(&id)
                            && state.trouble == Some(Stuck::Missing)
                        {
                            state.wait_until = self.schedule.map(|schedule| Instant::now() + schedule.floor);
                        }
                        waiting.remove(&id);
                        continue;
                    }
                    log::warn!("账号 {id} 的核实结果与原资料不符，未采用");
                    SourceError::Invalid
                }
                Ok(_) => SourceError::Invalid,
                Err(error) => error,
            };
            if pending {
                self.back_off(&id, &username, &failure);
            } else {
                let wait_until = Some(Instant::now() + IDENTITY_RETRY);
                self.states().insert(key, SourceState { username, wait_until, ..Default::default() });
            }
        }
        Ok(waiting)
    }
}

/// 写入核实后的账号资料。编号或用户名对不上时拒绝，防止改名后被他人顶替。
pub fn apply_user(db: &Connection, source_id: &str, user: &XUser) -> Result<()> {
    if feed_identity(&user.id) {
        // 已经有数字编号的账号，不能被只认用户名的结果冲掉。
        let sql = "SELECT 1 FROM x_sources WHERE id = ?1 AND username = ?2 AND status = 'active'
                   AND x_user_id IS NOT NULL";
        if exists(db, sql, [source_id, &user.username])? {
            return Ok(());
        }
    }
    let changed = db.execute(
        "UPDATE x_sources SET x_user_id = ?2, display_name = ?3, profile_image_url = ?4, status = 'active',
            updated_at = ?6
         WHERE id = ?1 AND username = ?5 AND status != 'disabled'
         AND (x_user_id IS NULL OR x_user_id = ?2 OR x_user_id LIKE 'rss:%')",
        params![source_id, user.id, user.name, user.avatar, user.username, clock::now_text()],
    )?;
    anyhow::ensure!(changed == 1, "账号资料不符");
    Ok(())
}

fn newer(a: Option<String>, b: Option<String>) -> Option<String> {
    [a, b].into_iter().flatten().max_by_key(|id| id_number(id))
}

fn load_plans(db: &Connection) -> Result<Vec<Plan>> {
    let limited = rules::over_limit(db)?;
    let sql = format!(
        "SELECT s.id, s.x_user_id, s.username, s.last_seen_post_id, l.id, l.last_seen_post_id,
         max(l.created_at, coalesce(r.activated_at, r.updated_at)), r.id {ACTIVE_LINKS} ORDER BY s.id, l.id"
    );
    let mut plans: Vec<Plan> = Vec::new();
    let mut shared: HashMap<String, Option<String>> = HashMap::new();
    let rows = list(db, &sql, [], |row| {
        let link = Link { id: row.get(4)?, since: row.get(5)?, start: store::stamp(row, 6)? };
        let head: (String, String, String) = (row.get(0)?, row.get(1)?, row.get(2)?);
        Ok((head, row.get::<_, Option<String>>(3)?, link, row.get::<_, String>(7)?))
    })?;
    for ((source_id, user_id, username), global, mut link, rule) in rows {
        if limited.contains(&rule) {
            continue;
        }
        link.since = link.since.filter(|id| id_number(id).is_some());
        shared.insert(source_id.clone(), global);
        if plans.last().is_none_or(|plan| plan.source_id != source_id) {
            plans.push(Plan { source_id, user_id, username, since: None, start: None, links: Vec::new() });
        }
        let links = &mut plans.last_mut().expect("上面刚放入").links;
        match links.last_mut().filter(|last| last.id == link.id) {
            // 同一关注下有几条规则时，从最早启用的那条算起。
            Some(last) => last.start = last.start.min(link.start),
            None => links.push(link),
        }
    }
    for plan in &mut plans {
        let known: Vec<_> = plan.links.iter().filter_map(|link| link.since.clone()).collect();
        if known.len() == plan.links.len() {
            plan.since = known.into_iter().min_by_key(|id| id_number(id));
        } else if let Some(global) = shared[&plan.source_id].clone().filter(|id| id_number(id).is_some()) {
            // 新加入的关注没有自己的位置。仅当全局位置早于它的启用时间，才能借用。
            let sql = "SELECT x_created_at FROM x_posts WHERE x_source_id = ?1 AND x_post_id = ?2";
            let at = find(db, sql, [&plan.source_id, &global], |row| store::stamp(row, 0))?;
            let earliest = plan.links.iter().filter(|link| link.since.is_none()).map(|link| link.start).min();
            if at.is_some() && at < earliest {
                plan.since = known.into_iter().chain([global]).min_by_key(|id| id_number(id));
            }
        }
        if plan.since.is_none() {
            // X 的时间只到秒，向下取整。
            plan.start = plan
                .links
                .iter()
                .map(|link| link.start)
                .min()
                .and_then(|s| Stamp::from_timestamp(s.timestamp(), 0));
        }
    }
    Ok(plans)
}

fn active_links(db: &Connection, source_id: &str) -> Result<HashSet<String>> {
    let limited = rules::over_limit(db)?;
    let sql = format!("SELECT l.id, r.id {ACTIVE_LINKS} AND s.id = ?1");
    let rows: Vec<(String, String)> = list(db, &sql, [source_id], |row| Ok((row.get(0)?, row.get(1)?)))?;
    Ok(rows.into_iter().filter(|(_, rule)| !limited.contains(rule)).map(|(link, _)| link).collect())
}

/// 读取位置只进不退。
fn advance(db: &Connection, plan: &Plan, eligible: &HashSet<String>, position: &str) -> Result<()> {
    let active = active_links(db, &plan.source_id)?;
    let behind = |current: Option<String>| current.as_deref().and_then(id_number) < id_number(position);
    for link in eligible.iter().filter(|id| active.contains(*id)) {
        let sql = "SELECT last_seen_post_id FROM workspace_x_sources WHERE id = ?1";
        if find(db, sql, [link], |row| row.get(0))?.is_some_and(behind) {
            db.execute(
                "UPDATE workspace_x_sources SET last_seen_post_id = ?2 WHERE id = ?1",
                [link, position],
            )?;
        }
    }
    let sql = "SELECT last_seen_post_id FROM x_sources WHERE id = ?1";
    if find(db, sql, [&plan.source_id], |row| row.get(0))?.is_some_and(behind) {
        db.execute("UPDATE x_sources SET last_seen_post_id = ?2 WHERE id = ?1", [&plan.source_id, position])?;
    }
    Ok(())
}

/// 状况没变就不写，免得每轮都动磁盘。
fn save_health(db: &Connection, plan: &Plan, issue: Option<&str>) -> Result<()> {
    for link in &plan.links {
        let sql = "SELECT 1 FROM workspace_x_sources WHERE id = ?1 AND collection_issue IS NOT ?2";
        if exists(db, sql, params![link.id, issue])? {
            let since = issue.map(|_| clock::now_text());
            db.execute(
                "UPDATE workspace_x_sources SET collection_issue = ?2, collection_issue_since = ?3 WHERE id = ?1",
                params![link.id, issue, since],
            )?;
        }
    }
    Ok(())
}
