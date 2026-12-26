//! 读取 X 持续出问题时，私聊提醒管理员。
//!
//! 只报持续故障，同类合并成一条，恢复时再说一声。提醒发送失败不影响采集和转发。

use std::{collections::HashMap, sync::Arc, time::Duration};

use serde_json::json;
use tokio::time::Instant;

use crate::{
    collector::{Collector, Stuck},
    source::chain::{Fault, SourceChain},
    telegram::{Telegram, TelegramError},
};

/// 两次提醒至少隔这么久，时好时坏时不刷屏。
const QUIET: Duration = Duration::from_secs(30 * 60);
/// 没送达时过一会儿再试。
const RETRY: Duration = Duration::from_secs(5 * 60);
/// 一直没好，每天再提醒一次。
const REMIND: Duration = Duration::from_secs(24 * 3600);
const MAX_NAMES: usize = 8;

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
enum Incident {
    Account(String, Stuck),
    Source(Fault),
}

#[derive(PartialEq, Eq)]
enum Subject<'a> {
    Account(&'a str),
    Backend(&'a str),
}

impl Incident {
    fn subject(&self) -> Subject<'_> {
        match self {
            Self::Account(name, _) | Self::Source(Fault::Covered { username: name, .. }) => {
                Subject::Account(name)
            }
            Self::Source(Fault::Down { backend } | Fault::LockedOut { backend }) => Subject::Backend(backend),
        }
    }
}

pub struct Alerts {
    chain: Arc<SourceChain>,
    telegram: Arc<dyn Telegram>,
    recipients: Vec<i64>,
    /// 已经说过的事，以及何时说的。
    told: HashMap<Incident, Instant>,
    quiet_until: Option<Instant>,
}

impl Alerts {
    pub fn new(chain: Arc<SourceChain>, telegram: Arc<dyn Telegram>, recipients: Vec<i64>) -> Self {
        Self { chain, telegram, recipients, told: HashMap::new(), quiet_until: None }
    }

    /// 每轮采集后看一眼，有新情况才发。
    pub async fn check(&mut self, collector: &Collector) {
        let watched = collector.watched();
        self.told.retain(|incident, _| match incident.subject() {
            Subject::Account(name) => watched.contains_key(name),
            Subject::Backend(_) => true,
        });
        let accounts = collector.stuck().into_iter().map(|(name, why)| Incident::Account(name, why));
        let sources = self.chain.faults().into_iter().filter(|fault| match fault {
            Fault::Covered { username, .. } => watched.get(username) == Some(&true),
            _ => true,
        });
        let current: Vec<_> = accounts.chain(sources.map(Incident::Source)).collect();
        let now = Instant::now();
        if self.quiet_until.is_some_and(|until| now < until) {
            return;
        }
        let fresh = |incident: &&Incident| self.told.get(incident).is_none_or(|at| now - *at >= REMIND);
        let started: Vec<_> = current.iter().filter(fresh).collect();
        // 原因或备用来源变化、退避中、太久没有请求，都不能证明故障已解除。
        let ended: Vec<_> = self
            .told
            .keys()
            .filter(|known| {
                !current.iter().any(|incident| incident.subject() == known.subject())
                    && match known.subject() {
                        Subject::Account(name) => {
                            watched.get(name) == Some(&true) && !self.chain.waiting_for_primary(name)
                        }
                        Subject::Backend(name) => self.chain.recovered(name),
                    }
            })
            .collect();
        if started.is_empty() && ended.is_empty() {
            return;
        }
        let text = compose(&started, &ended);
        if !self.send(&text).await {
            self.quiet_until = Some(now + RETRY);
            return;
        }
        let ended: Vec<_> = ended.into_iter().cloned().collect();
        let started: Vec<_> = started.into_iter().cloned().collect();
        self.told.retain(|known, _| {
            !ended.contains(known) && !started.iter().any(|incident| incident.subject() == known.subject())
        });
        self.told.extend(started.into_iter().map(|incident| (incident, now)));
        self.quiet_until = Some(now + QUIET);
    }

    /// 至少一位管理员收到才算送达。结果不明也算，宁可少一条也不重复打扰。
    async fn send(&self, text: &str) -> bool {
        let mut delivered = false;
        for recipient in &self.recipients {
            let params = json!({"chat_id": recipient, "text": text, "protect_content": true});
            match self.telegram.call("sendMessage", params, Vec::new()).await {
                Ok(_) | Err(TelegramError::Unknown { .. }) => delivered = true,
                Err(TelegramError::NotSent | TelegramError::Rejected { .. }) => {
                    log::warn!("读取故障提醒没有送达，请确认管理员已给机器人发过 /start");
                }
            }
        }
        delivered
    }
}

/// 挑出一类情况，把账号名并成一行。
fn names<'a>(incidents: &[&'a Incident], pick: impl Fn(&'a Incident) -> Option<&'a str>) -> Option<String> {
    let mut found: Vec<_> = incidents.iter().filter_map(|incident| pick(incident)).collect();
    found.sort_unstable();
    let shown: Vec<_> = found.iter().take(MAX_NAMES).map(|name| format!("@{name}")).collect();
    let more =
        if found.len() > MAX_NAMES { format!(" 等 {} 个账号", found.len()) } else { String::new() };
    (!found.is_empty()).then(|| format!("{}{more}", shown.join("、")))
}

fn describe(incidents: &[&Incident]) -> Vec<String> {
    let account = |wanted: Stuck| {
        names(incidents, move |incident| match incident {
            Incident::Account(name, why) if *why == wanted => Some(name.as_str()),
            _ => None,
        })
    };
    let mut lines = Vec::new();
    for incident in incidents {
        match incident {
            Incident::Source(Fault::LockedOut { backend }) => {
                lines.push(format!("{backend} 拒绝访问，请检查密钥、权限或余额。"));
            }
            Incident::Source(Fault::Down { backend }) => {
                lines.push(format!("{backend} 连续出错，是服务或网络故障，会自动重试。"));
            }
            _ => {}
        }
    }
    let mut covers: Vec<_> = incidents
        .iter()
        .filter_map(|incident| match incident {
            Incident::Source(Fault::Covered { backend, .. }) => Some(backend.as_str()),
            _ => None,
        })
        .collect();
    covers.sort_unstable();
    covers.dedup();
    for cover in covers {
        let covered = names(incidents, |incident| match incident {
            Incident::Source(Fault::Covered { username, backend }) if backend == cover => {
                Some(username.as_str())
            }
            _ => None,
        });
        lines.extend(covered.map(|who| format!("{who} 改由 {cover} 读取，转发照常。")));
    }
    lines.extend(
        account(Stuck::Unreadable)
            .map(|who| format!("{who} 暂时读不到。是接口故障，不是账号问题，恢复后会自动补上。")),
    );
    lines.extend(account(Stuck::Missing).map(|who| format!("{who} 查不到了，可能已改名或注销，请核对。")));
    lines.extend(account(Stuck::Denied).map(|who| format!("{who} 受保护或已被停用，读不到新帖。")));
    lines
}

fn compose(started: &[&Incident], ended: &[&Incident]) -> String {
    let mut parts = Vec::new();
    if !started.is_empty() {
        parts.push(format!("⚠️ 读取 X 出了问题\n{}", describe(started).join("\n")));
    }
    if !ended.is_empty() {
        let mut lines = Vec::new();
        for incident in ended {
            if let Incident::Source(Fault::Down { backend } | Fault::LockedOut { backend }) = incident {
                lines.push(format!("{backend} 不再报错。"));
            }
        }
        lines.extend(
            names(ended, |incident| match incident {
                Incident::Account(name, _) => Some(name),
                Incident::Source(Fault::Covered { username, .. }) => Some(username),
                Incident::Source(_) => None,
            })
            .map(|who| format!("{who} 不再异常。")),
        );
        lines.sort_unstable();
        lines.dedup();
        parts.push(format!("✅ 已解除\n{}", lines.join("\n")));
    }
    parts.join("\n\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 同类合并且分清账号和接口的问题() {
        let stuck: Vec<_> =
            (0..10).map(|index| Incident::Account(format!("cat{index}"), Stuck::Unreadable)).collect();
        let locked = Incident::Source(Fault::LockedOut { backend: "X 官方接口".into() });
        let gone = Incident::Account("old".into(), Stuck::Missing);
        let started: Vec<_> = stuck.iter().chain([&locked, &gone]).collect();
        let text = compose(&started, &[&stuck[0]]);
        assert!(text.contains("@cat7 等 10 个账号 暂时读不到。是接口故障"), "{text}");
        assert!(!text.contains("@cat8"));
        assert!(text.contains("X 官方接口 拒绝访问") && text.contains("@old 查不到了"));
        assert!(text.contains("✅ 已解除\n@cat0 不再异常。"), "{text}");
    }
}
