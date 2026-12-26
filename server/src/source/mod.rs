//! 读取 X 公开内容。
//!
//! `fxtwitter`、`xapi`、`rss` 各负责一种来源，`chain` 决定先用谁、出错时换谁，
//! `content` 把取回的帖子整理成可转发的正文。

pub mod chain;
pub mod content;
pub mod fxtwitter;
mod http;
mod json;
pub mod rss;
pub mod xapi;

use crate::{Fut, clock::Stamp};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RefKind {
    Reply,
    Quote,
    Repost,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MediaKind {
    Photo,
    Video,
    Gif,
}

impl MediaKind {
    /// 数据文件里沿用旧版的叫法。
    pub fn stored(self) -> &'static str {
        match self {
            Self::Photo => "photo",
            Self::Video => "video",
            Self::Gif => "animated_gif",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Media {
    pub key: String,
    pub kind: MediaKind,
    pub url: String,
    pub width: Option<i64>,
    pub height: Option<i64>,
    pub alt: Option<String>,
}

#[derive(Clone, Debug, Default)]
pub struct Article {
    pub title: String,
    pub body: String,
}

#[derive(Clone, Debug, Default)]
pub struct Poll {
    pub options: Vec<(String, Option<u64>)>,
    pub ends_at: Option<Stamp>,
    pub closed: Option<bool>,
}

#[derive(Clone, Debug, Default)]
pub struct Card {
    pub title: String,
    pub description: String,
    pub url: Option<String>,
}

/// 正文里的 t.co 短链，以及它实际指向哪里。
#[derive(Clone, Debug, Default)]
pub struct Link {
    pub short: String,
    pub expanded: Option<String>,
    pub media_key: Option<String>,
    pub title: String,
    pub description: String,
}

/// 从来源取回、尚未整理的一条帖子。
#[derive(Clone, Debug, Default)]
pub struct RawPost {
    pub id: String,
    pub text: String,
    pub created_at: Option<Stamp>,
    /// 发布这条动态的人。转帖时是转发者。
    pub author: Option<String>,
    pub reposted_from: Option<String>,
    pub replying_to: Option<String>,
    pub conversation_id: Option<String>,
    pub community_id: Option<String>,
    pub community_note: String,
    /// 敏感、受保护、仅订阅者可见等，只给链接，不外传内容。
    pub restricted: bool,
    pub paid: bool,
    pub article: Option<Article>,
    pub poll: Option<Poll>,
    pub card: Option<Card>,
    /// 有附件无法识别，需要提示读者去原帖查看。
    pub unsupported: bool,
    pub edits: Vec<String>,
    pub refs: Vec<(RefKind, Option<String>)>,
    /// 来源只给了原帖号，没有这次转发自己的编号。
    pub uses_original_id: bool,
    pub media: Vec<Media>,
    pub links: Vec<Link>,
    /// 被引用、回复或转发的帖子。
    pub nested: Vec<RawPost>,
}

impl RawPost {
    pub fn has(&self, kind: RefKind) -> bool {
        self.refs.iter().any(|(found, _)| *found == kind)
    }

    /// 转帖的原帖号。只有唯一且明确时才采用，绝不靠正文猜测。
    pub fn original_id(&self) -> Option<&str> {
        let mut ids =
            self.refs.iter().filter(|(kind, _)| *kind == RefKind::Repost).map(|(_, id)| id.as_deref());
        let first = ids.next()??;
        let unique = ids.all(|id| id == Some(first));
        (unique && (first != self.id || self.uses_original_id)).then_some(first)
    }
}

#[derive(Clone, Debug)]
pub struct XUser {
    pub id: String,
    pub username: String,
    pub name: String,
    pub avatar: Option<String>,
}

/// 读一页时间线。`since_id` 和 `start` 二选一，更早的内容不用返回。
#[derive(Clone, Debug)]
pub struct Query {
    pub user_id: String,
    pub username: String,
    pub since_id: Option<String>,
    pub start: Option<Stamp>,
    pub cursor: Option<String>,
}

#[derive(Clone, Debug, Default)]
pub struct Page {
    pub posts: Vec<RawPost>,
    pub next: Option<String>,
    /// 本页可能缺帖。仍可按 next 继续读取，但本次读取不能推进位置。
    pub truncated: bool,
    /// 来自只有近期内容的备用来源。帖子照发，但不能据此认定没有遗漏。
    pub partial: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SourceError {
    /// 反复核对后仍查不到这个账号。单次误报不算。
    NotFound,
    /// 账号受保护或已被停用。
    Denied,
    /// 来源拒绝我们访问：密钥无效、权限不足或余额用完。与账号无关。
    Unauthorized,
    /// 附带来源要求等待的秒数。
    RateLimited(Option<i64>),
    /// 连不上，或来源自己出了故障。
    Network,
    Invalid,
}

pub trait PostSource: Send + Sync {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>>;
    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>>;
}

/// 单次 HTTP 请求的时限不能约束所有来源依次查询的总耗时。
pub(crate) async fn lookup_with_timeout(
    source: &dyn PostSource,
    username: &str,
    budget: std::time::Duration,
) -> Result<XUser, SourceError> {
    tokio::time::timeout(budget, source.lookup(username)).await.unwrap_or_else(|_| {
        log::warn!("账号资料查询超时，本次未能核实");
        Err(SourceError::Network)
    })
}

/// 帖号按数值比较。X 的帖号随时间递增。
pub fn id_number(value: &str) -> Option<u128> {
    let valid = (1..=32).contains(&value.len()) && value.bytes().all(|b| b.is_ascii_digit());
    if valid { value.parse().ok() } else { None }
}

/// 只从 RSS 认得的账号没有数字编号，先用「rss:用户名」代替。
pub fn feed_identity(id: &str) -> bool {
    id.starts_with("rss:")
}

pub fn valid_username(value: &str) -> bool {
    (1..=15).contains(&value.len()) && value.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

/// 从「@用户名」或主页链接里取出用户名，统一成小写。
pub fn parse_username(input: &str) -> Option<String> {
    let input = input.trim();
    let name = match input.find("://") {
        None if !input.contains('/') => input.strip_prefix('@').unwrap_or(input).to_owned(),
        found => {
            let url = url::Url::parse(&match found {
                Some(_) => input.to_owned(),
                None => format!("https://{input}"),
            })
            .ok()?;
            if !matches!(url.scheme(), "http" | "https") || !content::is_x_host(url.host_str()?) {
                return None;
            }
            let path = url.path().trim_matches('/').to_owned();
            if matches!(path.as_str(), "home" | "explore" | "search" | "i" | "settings" | "messages") {
                return None;
            }
            path
        }
    };
    valid_username(&name).then(|| name.to_lowercase())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 用户名认得常见写法() {
        for input in ["@NASA", "nasa", " https://x.com/NASA?s=20 ", "twitter.com/nasa/"] {
            assert_eq!(parse_username(input).as_deref(), Some("nasa"), "{input}");
        }
        for input in ["", "中文", "https://x.com/nasa/status/1", "https://evil.com/nasa", "x.com/home"] {
            assert_eq!(parse_username(input), None, "{input}");
        }
    }

    #[test]
    fn 原帖号不明确时不采用() {
        let mut post = RawPost { id: "9".into(), ..Default::default() };
        assert_eq!(post.original_id(), None);
        post.refs = vec![(RefKind::Repost, Some("5".into()))];
        assert_eq!(post.original_id(), Some("5"));
        post.refs.push((RefKind::Repost, Some("6".into())));
        assert_eq!(post.original_id(), None);
        post.refs = vec![(RefKind::Repost, Some("9".into()))];
        assert_eq!(post.original_id(), None);
        post.uses_original_id = true;
        assert_eq!(post.original_id(), Some("9"));
    }
}
