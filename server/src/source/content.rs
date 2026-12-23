//! 把帖子整理成要发送的正文：补上引用、投票、文章、卡片等文字说明，隐去受限内容。

use std::{collections::HashSet, sync::LazyLock};

use regex_lite::Regex;
use url::Url;

use super::{Link, Media, MediaKind, Poll, RawPost, RefKind, id_number};
use crate::clock;

const MAX_CHARS: usize = 120_000;
const MAX_REFERENCES: usize = 8;
const MAX_DEPTH: usize = 3;
pub const MAX_MEDIA: usize = 40;

static SHORT_LINK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"https?://t\.co/[A-Za-z0-9]+").unwrap());
static X_PAGE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)https?://(?:(?:www|mobile|m)\.)?(?:x|twitter)\.com/i/(?:spaces|broadcasts|article|communities|events|lists)/[A-Za-z0-9_-]{1,128}",
    )
    .unwrap()
});

#[derive(Clone, Debug, Default)]
pub struct Content {
    pub text: String,
    pub media: Vec<Media>,
    /// 已确认只是指向附件的短链，发送时可以去掉。
    pub short_urls: Vec<String>,
    pub restricted: bool,
    /// 这份正文比普通时间线更完整，可以覆盖较短的旧文。
    pub expanded: bool,
}

pub fn post_link(id: &str) -> String {
    format!("https://x.com/i/web/status/{id}")
}

pub fn is_x_host(host: &str) -> bool {
    let host = host.to_ascii_lowercase();
    let host = ["www.", "mobile.", "m."].iter().find_map(|p| host.strip_prefix(p)).unwrap_or(&host);
    matches!(host, "x.com" | "twitter.com")
}

/// 可以展示给读者的普通网页链接。只展示，程序不会去访问。
pub fn web_link(value: &str) -> Option<String> {
    if value.is_empty() || value.len() > 2048 || value.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return None;
    }
    let url = Url::parse(value).ok()?;
    let public = matches!(url.host(), Some(url::Host::Domain(name)) if name.contains('.'));
    (matches!(url.scheme(), "http" | "https")
        && public
        && url.username().is_empty()
        && url.password().is_none())
    .then(|| value.to_owned())
}

pub fn strip_short_links(text: &str) -> String {
    SHORT_LINK.replace_all(text, "").into_owned()
}

pub fn short_links(text: &str) -> HashSet<&str> {
    SHORT_LINK.find_iter(text).map(|found| found.as_str()).collect()
}

/// 去掉已确认的附件短链。短链前后若还连着别的网址字符，说明它是更长链接的一部分，保留。
pub fn without_media_links(text: &str, confirmed: &[String]) -> String {
    let mut result = String::with_capacity(text.len());
    let mut last = 0;
    for found in SHORT_LINK.find_iter(text) {
        if confirmed.iter().any(|url| url == found.as_str()) && stands_alone(text, found.start(), found.end())
        {
            result.push_str(&text[last..found.start()]);
            last = found.end();
        }
    }
    if last == 0 {
        return text.to_owned();
    }
    result.push_str(&text[last..]);
    result.split('\n').map(str::trim_end).collect::<Vec<_>>().join("\n").trim_end().to_owned()
}

fn stands_alone(text: &str, start: usize, end: usize) -> bool {
    let joins = |c: char| c.is_ascii_alphanumeric() || "_:/?%#=&+-".contains(c);
    let before = text[..start].chars().next_back().is_some_and(|c| joins(c) || c == '.');
    let mut after = text[end..].chars();
    let after = match after.next() {
        Some('.') => after.next().is_some_and(|c| c.is_ascii_alphanumeric()),
        Some(c) => joins(c) && c != ':',
        None => false,
    };
    !before && !after
}

pub fn normalize(post: &RawPost) -> Content {
    let mut content = Renderer { remaining: MAX_REFERENCES, visited: HashSet::new() }.render(post, 0);
    if content.text.chars().count() > MAX_CHARS {
        let tail = format!("\n\n内容过长，请在 X 查看全文 {}", post_link(&post.id));
        content.text = content.text.chars().take(MAX_CHARS - tail.chars().count()).collect();
        content.text.push_str(&tail);
    }
    content
}

struct Renderer {
    remaining: usize,
    visited: HashSet<String>,
}

impl Renderer {
    fn render(&mut self, post: &RawPost, depth: usize) -> Content {
        self.visited.insert(post.id.clone());
        let withheld = |what: &str, id: &str| Content {
            text: format!("{what}可能敏感或受限，请在 X 查看 {}", post_link(id)),
            restricted: true,
            ..Default::default()
        };
        if post.restricted {
            return withheld("内容", &post.id);
        }
        // 转帖预览会照搬原帖文字，原帖受限时必须先拦下。
        let hidden = post.nested.iter().find(|child| {
            child.restricted
                && post.refs.iter().any(|(k, id)| *k == RefKind::Repost && id.as_deref() == Some(&child.id))
        });
        if let Some(child) = hidden {
            return withheld("转帖内容", &child.id);
        }

        let mut content = Content {
            media: post.media.iter().take(MAX_MEDIA).cloned().collect(),
            expanded: post.article.as_ref().is_some_and(|article| !article.body.is_empty()),
            ..Default::default()
        };
        content.short_urls = confirmed_links(post, &content.media);
        let mut parts = Vec::new();
        if post.paid {
            parts.push("作者已标注付费合作".to_owned());
        }
        if !post.text.trim().is_empty() {
            parts.push(post.text.clone());
        }
        extras(post, &mut parts);
        if post.unsupported || content.media.len() < post.media.len() {
            parts.push(format!("部分附件需在 X 查看 {}", post_link(&post.id)));
        }

        for (kind, target) in &post.refs {
            if self.remaining == 0 {
                break;
            }
            self.remaining -= 1;
            let child = post.nested.iter().find(|child| Some(&child.id) == target.as_ref());
            let name = match child {
                Some(child) if child.restricted => None,
                Some(child) => child.author.as_ref(),
                None => match kind {
                    RefKind::Reply => post.replying_to.as_ref(),
                    RefKind::Repost => post.reposted_from.as_ref(),
                    RefKind::Quote => None,
                },
            };
            let mut label = match kind {
                RefKind::Reply => "回复",
                RefKind::Quote => "引用",
                RefKind::Repost => "转帖",
            }
            .to_owned();
            if let Some(name) = name {
                label.push_str(&format!(" @{name}"));
            }
            if let Some(id) = target {
                label.push_str(&format!(" {}", post_link(id)));
            }
            if target.as_ref() == Some(&post.id) {
                if *kind == RefKind::Repost && name.is_some() {
                    parts.insert(0, label);
                }
                continue;
            }
            if let Some(child) = child.filter(|child| depth < MAX_DEPTH && !self.visited.contains(&child.id))
            {
                let nested = self.render(child, depth + 1);
                if *kind == RefKind::Repost && !(nested.text.is_empty() && nested.media.is_empty()) {
                    if nested.restricted {
                        return nested;
                    }
                    // 转帖自己没有评论，直接用原帖的完整正文和附件。
                    content.expanded = nested.expanded || !nested.text.is_empty();
                    content.short_urls = nested.short_urls;
                    if !nested.media.is_empty() {
                        content.media = nested.media;
                    }
                    parts = vec![label, nested.text];
                    continue;
                }
                if nested.restricted {
                    label.push_str("（内容可能敏感或受限）");
                } else {
                    if !nested.text.is_empty() {
                        label.push_str(&format!("\n{}", nested.text));
                    }
                    if !nested.media.is_empty() {
                        label.push_str(&format!("\n{}", describe_media(&nested.media)));
                    }
                }
            }
            if target.is_some() || name.is_some() {
                parts.push(label);
            }
        }
        parts.retain(|part| !part.is_empty());
        content.text = parts.join("\n\n");
        content
    }
}

/// 引用或回复对象的附件只用文字说明，不当作本帖附件发送。
fn describe_media(media: &[Media]) -> String {
    let mut lines: Vec<String> = media
        .iter()
        .take(4)
        .enumerate()
        .map(|(index, item)| {
            let label = match item.kind {
                MediaKind::Photo => "图片",
                MediaKind::Video => "视频",
                MediaKind::Gif => "动图",
            };
            format!("〔{label} {}〕{}", index + 1, cut(item.alt.as_deref().unwrap_or_default(), 512))
        })
        .collect();
    if media.len() > 4 {
        lines.push(format!("另有 {} 个附件，可在原帖查看", media.len() - 4));
    }
    lines.join("\n")
}

fn extras(post: &RawPost, parts: &mut Vec<String>) {
    let link = post_link(&post.id);
    if let Some(community) = &post.community_id {
        let target = format!("https://x.com/i/communities/{community}");
        if !post.text.contains(&target) {
            parts.push(format!("社区帖 {target}"));
        }
    }
    let numbers: Vec<_> = post.edits.iter().filter_map(|id| id_number(id)).collect();
    if (2..=16).contains(&numbers.len())
        && post.edits.last() == Some(&post.id)
        && numbers.is_sorted_by(|a, b| a < b)
    {
        parts.push(format!("已编辑 · 初版 {}", post_link(&post.edits[0])));
    }
    if let Some(article) = &post.article {
        let mut lines = Vec::new();
        let (title, body) = (cut(&article.title, 512), article.body.as_str());
        if !title.is_empty() && !post.text.contains(&title) && !body.starts_with(&title) {
            lines.push(title.as_str());
        }
        if !body.is_empty() && !post.text.contains(body) {
            lines.push(body);
        }
        if !lines.is_empty() {
            parts.push(format!("文章\n{}", lines.join("\n\n")));
        } else if title.is_empty() && body.is_empty() {
            parts.push(format!("在 X 查看文章 {link}"));
        }
    }
    let note = post.community_note.trim();
    if !note.is_empty() {
        let more = if note.chars().count() > 4096 {
            format!("\n在 X 查看完整注释 {link}")
        } else {
            String::new()
        };
        parts.push(format!("社区注释\n{}{more}", cut(note, 4096)));
    }
    if let Some(poll) = &post.poll {
        parts.push(poll_text(poll, &link));
    }
    cards(post, parts);
}

/// 频道里只能展示投票当时的样子，参与投票要去 X。
fn poll_text(poll: &Poll, link: &str) -> String {
    let state = match poll.closed {
        Some(true) => " · 已结束",
        Some(false) => " · 进行中",
        None => "",
    };
    let mut lines = vec![format!("投票快照{state}")];
    for (label, votes) in &poll.options {
        let votes = votes.map(|count| format!(" · {count} 票")).unwrap_or_default();
        lines.push(format!("• {}{votes}", cut(label, 256)));
    }
    if let Some(end) = poll.ends_at {
        lines.push(format!("截止时间 {} 北京时间", clock::beijing_minute(end)));
    }
    let hint = if poll.options.is_empty() { "投票选项需在 X 查看" } else { "在 X 查看投票" };
    lines.push(format!("{hint} {link}"));
    lines.join("\n")
}

fn cards(post: &RawPost, parts: &mut Vec<String>) {
    let mut links: Vec<Link> = Vec::new();
    let direct = post.card.as_ref().and_then(|card| card.url.clone());
    if let Some(card) = &post.card {
        links.push(Link {
            expanded: direct.clone(),
            title: card.title.clone(),
            description: card.description.clone(),
            ..Default::default()
        });
    }
    links.extend(post.links.iter().take(32).cloned());
    // 有的来源把链接直接展开写在正文里。
    links.extend(
        X_PAGE
            .find_iter(&post.text)
            .map(|m| Link { expanded: Some(m.as_str().to_owned()), ..Default::default() }),
    );

    let mut seen = HashSet::new();
    let mut count = 0;
    for link in links {
        let label = link.expanded.as_deref().and_then(x_page_label);
        let is_card = link.expanded == direct;
        let points_to_post = link.expanded.as_deref().is_some_and(|url| {
            Url::parse(url)
                .is_ok_and(|u| u.host_str().is_some_and(is_x_host) && u.path().contains("/status/"))
        });
        if points_to_post || (link.media_key.is_some() && label.is_none()) || count >= 4 {
            continue;
        }
        let (title, description) = (cut(&link.title, 256), cut(&link.description, 512));
        if label.is_none() && title.is_empty() && description.is_empty() && !is_card {
            continue;
        }
        // 没有网址的卡片至少给出原帖链接。
        let target = link.expanded.clone().or_else(|| is_card.then(|| post_link(&post.id)));
        if !target.iter().all(|url| seen.insert(url.clone())) {
            continue;
        }
        let mut lines = vec![label.unwrap_or("链接卡片").to_owned()];
        for value in [Some(title), Some(description), target].into_iter().flatten() {
            if !value.is_empty() && !post.text.contains(&value) && !lines.contains(&value) {
                lines.push(value);
            }
        }
        if lines.len() > 1 || label.is_some() {
            parts.push(lines.join("\n"));
            count += 1;
        }
    }
}

fn x_page_label(value: &str) -> Option<&'static str> {
    let url = Url::parse(value).ok().filter(|url| url.host_str().is_some_and(is_x_host))?;
    let mut path = url.path_segments()?;
    if path.next() != Some("i") {
        return None;
    }
    match (path.next()?, path.next()?) {
        (_, "") => None,
        ("spaces", _) => Some("X Spaces"),
        ("broadcasts", _) => Some("X 直播"),
        ("article", _) => Some("X 文章"),
        ("communities", _) => Some("X 社区"),
        ("events", _) => Some("X 活动"),
        ("lists", _) => Some("X 列表"),
        _ => None,
    }
}

/// 只有明确指向本帖附件的短链才能删，其他链接是作者写的内容。
fn confirmed_links(post: &RawPost, media: &[Media]) -> Vec<String> {
    if media.is_empty() {
        return Vec::new();
    }
    let own_attachment = |url: &str| {
        let Ok(url) = Url::parse(url) else { return false };
        let Some(segments) = url.path_segments() else { return false };
        let segments: Vec<_> = segments.collect();
        url.host_str().is_some_and(is_x_host)
            && matches!(segments[..], [.., "status", id, "photo" | "video", _] if id == post.id)
    };
    let mut result: Vec<String> = Vec::new();
    for link in &post.links {
        let matched = link.media_key.as_ref().is_some_and(|key| media.iter().any(|item| &item.key == key))
            || link.expanded.as_deref().is_some_and(own_attachment);
        if matched && !result.contains(&link.short) {
            result.push(link.short.clone());
        }
    }
    result
}

fn cut(value: &str, limit: usize) -> String {
    let value = value.trim();
    if value.chars().count() <= limit {
        return value.to_owned();
    }
    value.chars().take(limit).chain(['…']).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::source::{Article, Card};

    fn post(id: &str, text: &str) -> RawPost {
        RawPost { id: id.into(), text: text.into(), ..Default::default() }
    }

    fn photo(key: &str) -> Media {
        Media {
            key: key.into(),
            kind: MediaKind::Photo,
            url: format!("https://pbs.twimg.com/media/{key}.jpg"),
            width: None,
            height: None,
            alt: Some("一只猫".into()),
        }
    }

    #[test]
    fn 受限内容只留链接() {
        let mut outer = post("1", "RT 泄露的文字");
        outer.refs = vec![(RefKind::Repost, Some("2".into()))];
        outer.nested = vec![RawPost { restricted: true, ..post("2", "秘密") }];
        let content = normalize(&outer);
        assert!(content.restricted && !content.text.contains("泄露") && !content.text.contains("秘密"));

        outer.refs = vec![(RefKind::Quote, Some("2".into()))];
        let content = normalize(&outer);
        assert!(!content.restricted && !content.text.contains("秘密"));
        assert!(content.text.contains("内容可能敏感或受限"));
    }

    #[test]
    fn 转帖用原帖正文与附件() {
        let mut outer = post("1", "RT @cat: 截断…");
        outer.refs = vec![(RefKind::Repost, Some("2".into()))];
        outer.nested =
            vec![RawPost {
                author: Some("cat".into()), media: vec![photo("a")], ..post("2", "完整正文")
            }];
        let content = normalize(&outer);
        assert_eq!(content.text, "转帖 @cat https://x.com/i/web/status/2\n\n完整正文");
        assert_eq!(content.media.len(), 1);
        assert!(content.expanded);
    }

    #[test]
    fn 引用的附件只作说明() {
        let mut outer = post("1", "看这个");
        outer.refs = vec![(RefKind::Quote, Some("2".into()))];
        outer.nested = vec![RawPost { media: vec![photo("a")], ..post("2", "") }];
        let content = normalize(&outer);
        assert!(content.media.is_empty());
        assert!(content.text.ends_with("〔图片 1〕一只猫"));
    }

    #[test]
    fn 投票文章卡片都有文字() {
        let mut value = post("1", "正文");
        value.poll = Some(Poll { options: vec![("好".into(), Some(3))], ends_at: None, closed: Some(true) });
        value.article = Some(Article { title: "标题".into(), body: "长文".into() });
        value.card = Some(Card {
            title: "卡片".into(),
            description: String::new(),
            url: Some("https://a.example/".into()),
        });
        let text = normalize(&value).text;
        for expected in
            ["投票快照 · 已结束\n• 好 · 3 票", "文章\n标题\n\n长文", "链接卡片\n卡片\nhttps://a.example/"]
        {
            assert!(text.contains(expected), "{text}");
        }
    }

    #[test]
    fn 只删确认过的附件短链() {
        let confirmed = ["https://t.co/abc".to_owned()];
        let clean = |text| without_media_links(text, &confirmed);
        assert_eq!(clean("你好 https://t.co/abc"), "你好");
        assert_eq!(clean("a https://t.co/other"), "a https://t.co/other");
        assert_eq!(clean("https://t.co/abc/x"), "https://t.co/abc/x");
        assert_eq!(clean("https://a.example/?u=https://t.co/abc"), "https://a.example/?u=https://t.co/abc");
        assert_eq!(clean("第一行 https://t.co/abc\n第二行"), "第一行\n第二行");
    }

    #[test]
    fn 附件短链需指向本帖() {
        let mut value = post("5", "图 https://t.co/a https://t.co/b");
        value.media = vec![photo("k")];
        value.links = ["5", "6"]
            .iter()
            .zip(["a", "b"])
            .map(|(id, short)| Link {
                short: format!("https://t.co/{short}"),
                expanded: Some(format!("https://x.com/cat/status/{id}/photo/1")),
                ..Default::default()
            })
            .collect();
        assert_eq!(normalize(&value).short_urls, ["https://t.co/a"]);
    }
}
