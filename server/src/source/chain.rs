//! 来源回退：先用主来源，读不到就依次换备用的，并记下各来源的健康状况。
//!
//! 只配了主来源时不做任何取舍，结果原样交给采集员。

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use tokio::time::Instant;

use super::{Page, PostSource, Query, SourceError, XUser, id_number};
use crate::Fut;

/// 持续这么久才算故障，偶尔失败不打扰人。
pub const OUTAGE: Duration = Duration::from_secs(15 * 60);
/// 这么久没再用到、也没再出错，就不再当作故障。
const STALE: Duration = Duration::from_secs(45 * 60);
const MAX_REST: u64 = 900;

pub struct Backend {
    pub name: String,
    pub source: Arc<dyn PostSource>,
    /// 说「账号不存在」是否可信。
    pub authoritative: bool,
}

#[derive(Default)]
struct Health {
    failures: u32,
    since: Option<Instant>,
    latest: Option<Instant>,
    /// 密钥或余额问题，等再久也不会自己好。
    locked_out: bool,
    rest_until: Option<Instant>,
}

/// 某个来源读不到某个账号。
struct Miss {
    strikes: u32,
    since: Instant,
    latest: Instant,
    rest_until: Instant,
    /// 期间由哪个来源代读。
    covered_by: Option<usize>,
}

#[derive(Default)]
struct State {
    health: Vec<Health>,
    misses: HashMap<(usize, String), Miss>,
}

/// 需要让管理员知道的来源状况。
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Fault {
    /// 持续失败。
    Down { backend: String },
    /// 拒绝访问，要人去处理密钥或余额。
    LockedOut { backend: String },
    /// 主来源一直读不到这个账号，正由备用来源代读。
    Covered { username: String, backend: String },
}

pub struct SourceChain {
    backends: Vec<Backend>,
    state: Mutex<State>,
}

impl SourceChain {
    /// 第一个是主来源，其余按次序备用。
    pub fn new(backends: Vec<Backend>) -> Self {
        assert!(!backends.is_empty(), "至少要有一个来源");
        let health = backends.iter().map(|_| Health::default()).collect();
        Self { backends, state: Mutex::new(State { health, misses: HashMap::new() }) }
    }

    pub fn names(&self) -> Vec<&str> {
        self.backends.iter().map(|backend| backend.name.as_str()).collect()
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn has_backup(&self) -> bool {
        self.backends.len() > 1
    }

    /// 眼下可以用的来源。全在休息时仍试一次主来源，除非它明确要求等待。
    fn candidates(&self, username: &str) -> Result<Vec<usize>, SourceError> {
        if !self.has_backup() {
            return Ok(vec![0]);
        }
        let (state, now) = (self.state(), Instant::now());
        let waiting = |index: usize| state.health[index].rest_until.filter(|until| *until > now);
        let ready: Vec<usize> = (0..self.backends.len())
            .filter(|index| waiting(*index).is_none())
            .filter(|index| {
                state.misses.get(&(*index, username.to_owned())).is_none_or(|miss| miss.rest_until <= now)
            })
            .collect();
        match (ready.is_empty(), waiting(0)) {
            (false, _) => Ok(ready),
            (true, None) => Ok(vec![0]),
            (true, Some(until)) => Err(SourceError::RateLimited(Some((until - now).as_secs().max(1) as i64))),
        }
    }

    fn succeeded(&self, index: usize, username: Option<&str>) {
        let mut state = self.state();
        state.health[index] = Health::default();
        let Some(username) = username else { return };
        state.misses.remove(&(index, username.to_owned()));
        for earlier in 0..index {
            if let Some(miss) = state.misses.get_mut(&(earlier, username.to_owned())) {
                miss.covered_by = Some(index);
            }
        }
    }

    fn failed(&self, index: usize, username: Option<&str>, error: &SourceError) {
        let (mut state, now) = (self.state(), Instant::now());
        // 账号自己的问题不算来源故障。
        if !matches!(error, SourceError::NotFound | SourceError::Denied) {
            let health = &mut state.health[index];
            if health.latest.is_some_and(|latest| now - latest > STALE) && !health.locked_out {
                *health = Health::default();
            }
            health.failures += 1;
            health.since.get_or_insert(now);
            health.latest = Some(now);
            health.locked_out = *error == SourceError::Unauthorized;
            let rest = match error {
                SourceError::Unauthorized => Some(MAX_REST),
                SourceError::RateLimited(after) => Some(after.map_or(60, |s| s as u64).min(MAX_REST)),
                _ => None,
            };
            health.rest_until = rest.map(|seconds| now + Duration::from_secs(seconds));
        }
        let Some(username) = username.filter(|_| self.has_backup()) else { return };
        state.misses.retain(|_, miss| now - miss.latest <= STALE);
        let miss = state.misses.entry((index, username.to_owned())).or_insert(Miss {
            strikes: 0,
            since: now,
            latest: now,
            rest_until: now,
            covered_by: None,
        });
        // 第一次失败下轮照常再试，之后越隔越久。
        let rest = match miss.strikes {
            0 => 0,
            strikes => (30 << strikes.min(5)).min(MAX_REST),
        };
        miss.strikes += 1;
        miss.latest = now;
        miss.rest_until = now + Duration::from_secs(rest);
    }

    /// 综合各来源的说法。可信的来源都说没有，才算没有。
    fn verdict(&self, errors: Vec<(usize, SourceError)>) -> SourceError {
        let mut trusted = errors.iter().filter(|(index, _)| self.backends[*index].authoritative).peekable();
        if trusted.peek().is_none() {
            return errors.into_iter().next().map_or(SourceError::Network, |(_, error)| error);
        }
        let doubt = trusted.find(|(_, error)| *error != SourceError::NotFound);
        doubt.map_or(SourceError::NotFound, |(_, error)| error.clone())
    }

    pub fn faults(&self) -> Vec<Fault> {
        let (state, now) = (self.state(), Instant::now());
        let mut faults = Vec::new();
        for (backend, health) in self.backends.iter().zip(&state.health) {
            let backend = backend.name.clone();
            if health.locked_out {
                faults.push(Fault::LockedOut { backend });
            } else if health.failures >= 4
                && health.since.is_some_and(|since| now - since >= OUTAGE)
                && health.latest.is_some_and(|latest| now - latest <= STALE)
            {
                faults.push(Fault::Down { backend });
            }
        }
        for ((index, username), miss) in &state.misses {
            if let Some(cover) = miss.covered_by
                && *index == 0
                && now - miss.since >= OUTAGE
                && now - miss.latest <= STALE
            {
                let backend = self.backends[cover].name.clone();
                faults.push(Fault::Covered { username: username.clone(), backend });
            }
        }
        faults
    }

    /// 从上次那个来源接着翻页。续读凭据只有原来源认得，中途失败就让采集员从头换来源重读。
    async fn resume(&self, query: &Query, cursor: &str) -> Result<Page, SourceError> {
        let parsed = cursor.split_once(':').and_then(|(index, rest)| Some((index.parse().ok()?, rest)));
        let (index, rest): (usize, _) =
            parsed.filter(|(index, _)| *index < self.backends.len()).ok_or(SourceError::Invalid)?;
        let query = Query { cursor: Some(rest.to_owned()), ..query.clone() };
        match self.backends[index].source.timeline(&query).await {
            Ok(page) => {
                self.succeeded(index, Some(&query.username));
                Ok(tagged(page, index))
            }
            Err(error) => {
                self.failed(index, Some(&query.username), &error);
                if !self.has_backup() {
                    return Err(error);
                }
                if let Some(miss) = self.state().misses.get_mut(&(index, query.username.clone())) {
                    miss.rest_until = miss.rest_until.max(Instant::now() + Duration::from_secs(90));
                }
                Err(SourceError::Network)
            }
        }
    }
}

/// 在续读凭据前标上来源的序号。
fn tagged(mut page: Page, index: usize) -> Page {
    page.next = page.next.map(|next| format!("{index}:{next}"));
    page
}

impl PostSource for SourceChain {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
        Box::pin(async move {
            let mut errors = Vec::new();
            let now = Instant::now();
            for (index, backend) in self.backends.iter().enumerate() {
                let resting = self.state().health[index].rest_until.is_some_and(|until| until > now);
                if resting && self.has_backup() && index + 1 < self.backends.len() {
                    errors.push((index, SourceError::Network));
                    continue;
                }
                match backend.source.lookup(username).await {
                    Ok(user) => {
                        self.succeeded(index, None);
                        return Ok(user);
                    }
                    Err(error) => {
                        self.failed(index, None, &error);
                        // 受保护的账号不换来源绕过去。
                        if error == SourceError::Denied {
                            return Err(error);
                        }
                        errors.push((index, error));
                    }
                }
            }
            Err(self.verdict(errors))
        })
    }

    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
        Box::pin(async move {
            if let Some(cursor) = &query.cursor {
                return self.resume(query, cursor).await;
            }
            let mut errors = Vec::new();
            for index in self.candidates(&query.username)? {
                // 官方接口只认数字编号，还没查到编号的账号跳过它。
                match self.backends[index].source.timeline(query).await {
                    Ok(page) => {
                        self.succeeded(index, Some(&query.username));
                        return Ok(tagged(page, index));
                    }
                    Err(SourceError::Invalid) if index > 0 && id_number(&query.user_id).is_none() => {}
                    Err(error) => {
                        self.failed(index, Some(&query.username), &error);
                        if error == SourceError::Denied {
                            return Err(error);
                        }
                        errors.push((index, error));
                    }
                }
            }
            Err(self.verdict(errors))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 按安排好的结果作答，并记下被问了几次。
    #[derive(Default)]
    struct Scripted {
        error: Mutex<Option<SourceError>>,
        asked: Mutex<Vec<Option<String>>>,
        next: Option<String>,
    }

    impl Scripted {
        fn set(&self, error: Option<SourceError>) {
            *self.error.lock().unwrap() = error;
        }

        fn asked(&self) -> usize {
            self.asked.lock().unwrap().len()
        }
    }

    impl PostSource for Scripted {
        fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
            let user = XUser { id: "7".into(), username: username.into(), name: String::new(), avatar: None };
            let result = self.error.lock().unwrap().clone().map_or(Ok(user), Err);
            Box::pin(async { result })
        }

        fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
            self.asked.lock().unwrap().push(query.cursor.clone());
            let page = Page { next: self.next.clone(), ..Default::default() };
            let result = self.error.lock().unwrap().clone().map_or(Ok(page), Err);
            Box::pin(async { result })
        }
    }

    fn query() -> Query {
        Query {
            user_id: "7".into(),
            username: "cat".into(),
            since_id: Some("1".into()),
            start: None,
            cursor: None,
        }
    }

    fn chain(sources: &[&Arc<Scripted>]) -> SourceChain {
        let backend = |(index, source): (usize, &&Arc<Scripted>)| Backend {
            name: format!("来源{index}"),
            source: (*source).clone(),
            authoritative: index < 2,
        };
        SourceChain::new(sources.iter().enumerate().map(backend).collect())
    }

    #[tokio::test(start_paused = true)]
    async fn 主来源故障时换备用并越隔越久才回头试() {
        let (first, second) = (Arc::new(Scripted::default()), Arc::new(Scripted::default()));
        let chain = chain(&[&first, &second]);
        chain.timeline(&query()).await.unwrap();
        assert_eq!((first.asked(), second.asked()), (1, 0));

        first.set(Some(SourceError::Network));
        for _ in 0..30 {
            chain.timeline(&query()).await.unwrap();
            tokio::time::advance(Duration::from_secs(60)).await;
        }
        assert_eq!(second.asked(), 30);
        assert!((4..10).contains(&first.asked()), "主来源被试了 {} 次", first.asked());
        let faults = chain.faults();
        assert!(faults.contains(&Fault::Down { backend: "来源0".into() }));
        assert!(faults.contains(&Fault::Covered { username: "cat".into(), backend: "来源1".into() }));

        first.set(None);
        tokio::time::advance(Duration::from_secs(MAX_REST)).await;
        chain.timeline(&query()).await.unwrap();
        assert_eq!((second.asked(), chain.faults()), (30, vec![]));
    }

    #[tokio::test(start_paused = true)]
    async fn 只有主来源时原样转达不跳过() {
        let only = Arc::new(Scripted::default());
        let chain = chain(&[&only]);
        for error in [SourceError::RateLimited(Some(30)), SourceError::NotFound, SourceError::Network] {
            only.set(Some(error.clone()));
            assert_eq!(chain.timeline(&query()).await.unwrap_err(), error);
        }
        assert_eq!(only.asked(), 3);
    }

    #[tokio::test(start_paused = true)]
    async fn 可信来源都说没有才算不存在() {
        let sources: Vec<_> = (0..3).map(|_| Arc::new(Scripted::default())).collect();
        let chain = chain(&[&sources[0], &sources[1], &sources[2]]);
        sources[2].set(Some(SourceError::Network));
        sources[0].set(Some(SourceError::NotFound));
        sources[1].set(Some(SourceError::Network));
        assert_eq!(chain.lookup("cat").await.unwrap_err(), SourceError::Network);
        sources[1].set(Some(SourceError::NotFound));
        assert_eq!(chain.lookup("cat").await.unwrap_err(), SourceError::NotFound);
        sources[1].set(None);
        assert_eq!(chain.lookup("cat").await.unwrap().id, "7");
        // 受保护的账号到此为止，不再问别家。
        sources[0].set(Some(SourceError::Denied));
        assert_eq!(chain.timeline(&query()).await.unwrap_err(), SourceError::Denied);
        assert_eq!(sources[1].asked(), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn 密钥失效立即上报且暂停使用() {
        let (first, second) = (Arc::new(Scripted::default()), Arc::new(Scripted::default()));
        let chain = chain(&[&first, &second]);
        first.set(Some(SourceError::Network));
        second.set(Some(SourceError::Unauthorized));
        for _ in 0..5 {
            chain.timeline(&query()).await.unwrap_err();
        }
        assert_eq!(second.asked(), 1);
        assert_eq!(chain.faults(), [Fault::LockedOut { backend: "来源1".into() }]);
    }

    #[tokio::test(start_paused = true)]
    async fn 续读只找原来的来源() {
        let first = Arc::new(Scripted::default());
        let second = Arc::new(Scripted { next: Some("abc".into()), ..Default::default() });
        let chain = chain(&[&first, &second]);
        first.set(Some(SourceError::Network));
        let page = chain.timeline(&query()).await.unwrap();
        assert_eq!(page.next.as_deref(), Some("1:abc"));
        let resumed = Query { cursor: page.next, ..query() };
        chain.timeline(&resumed).await.unwrap();
        assert_eq!((first.asked(), second.asked()), (1, 2));
        assert_eq!(second.asked.lock().unwrap()[1].as_deref(), Some("abc"));
        assert!(chain.timeline(&Query { cursor: Some("9:x".into()), ..query() }).await.is_err());
    }
}
