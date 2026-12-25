//! 自建的 RSS 来源，例如 RSSHub、Nitter 或 XCancel。
//!
//! RSS 只有最近一二十条，还常常漏掉回复，所以只负责把看得到的帖子先送出去，
//! 不用来确认「读到哪了」。帖子必须带着本人的 X 帖子链接才采用。

mod html;

use std::{collections::HashSet, sync::LazyLock};

use regex_lite::Regex;
use reqwest::{Client, StatusCode, header};
use roxmltree::{Document, Node, ParsingOptions};
use url::Url;

use super::{
    Media, MediaKind, Page, PostSource, Query, RawPost, RefKind, SourceError, XUser, content, fxtwitter,
    http, id_number, valid_username,
};
use crate::{Fut, clock, config::Secret};

const PLACEHOLDER: &str = "{username}";
const MAX_NODES: u32 = 200_000;
const MAX_MEDIA: usize = 16;

static REPOSTED_BY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)^RT\s+by\s+@([A-Za-z0-9_]{1,15})(?:[:\s]|$)").unwrap());
static REPOST: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(?:RT\s|🔁|Reposted\s)").unwrap());
static REPLY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(?:(?:R to|Re|Reply to|Replying to)\s+@[A-Za-z0-9_]{1,15}|↩️|@[A-Za-z0-9_]{1,15}\s)")
        .unwrap()
});
static HANDLE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:^|[\s(/])@([A-Za-z0-9_]{1,15})(?:[\s)/]|$)").unwrap());

pub struct Rss {
    client: Client,
    /// 网址里可能带访问密钥，按密文对待。
    template: Secret,
    host: String,
}

/// 检查网址模板，返回主机名。用户名只能出现在路径或参数里。
pub fn check_template(template: &str) -> Option<String> {
    let url = Url::parse(&template.replace(PLACEHOLDER, "example_user")).ok()?;
    let host = url.host_str()?.to_owned();
    let valid = matches!(url.scheme(), "http" | "https")
        && template.contains(PLACEHOLDER)
        && !host.contains("example_user")
        && url.username().is_empty()
        && url.password().is_none()
        && url.fragment().is_none();
    valid.then_some(host)
}

impl Rss {
    pub fn new(template: Secret) -> anyhow::Result<Self> {
        let host = check_template(template.expose()).ok_or_else(|| anyhow::anyhow!("RSS 网址模板无效"))?;
        Ok(Self { client: http::client()?, template, host })
    }

    async fn read(&self, username: &str) -> Result<Vec<u8>, SourceError> {
        if !valid_username(username) {
            return Err(SourceError::Invalid);
        }
        let url = self.template.expose().replace(PLACEHOLDER, username);
        let accept = "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.1";
        let answer = http::fetch(self.client.get(url).header(header::ACCEPT, accept)).await?;
        match answer.status {
            StatusCode::OK => Ok(answer.body),
            StatusCode::TOO_MANY_REQUESTS => Err(SourceError::RateLimited(answer.retry_after)),
            StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN => Err(SourceError::Unauthorized),
            // 镜像站出故障时也爱报 404，不能据此认定账号不存在。
            _ => Err(SourceError::Network),
        }
    }
}

impl PostSource for Rss {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
        Box::pin(async move {
            let raw = self.read(username).await?;
            let feed = Feed::parse(&raw, &self.host, username)?;
            if !feed.verified {
                return Err(SourceError::Invalid);
            }
            Ok(XUser {
                id: format!("rss:{}", username.to_lowercase()),
                username: username.to_lowercase(),
                name: feed.name.unwrap_or_else(|| username.to_owned()),
                avatar: None,
            })
        })
    }

    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
        Box::pin(async move {
            let raw = self.read(&query.username).await?;
            let feed = Feed::parse(&raw, &self.host, &query.username)?;
            Ok(Page { posts: feed.since(query), partial: true, ..Default::default() })
        })
    }
}

struct Feed {
    name: Option<String>,
    /// 频道标明了是这个账号，或至少有一条本人的帖子。
    verified: bool,
    posts: Vec<RawPost>,
}

fn tag<'a>(node: &Node<'a, '_>) -> &'a str {
    node.tag_name().name()
}

/// 标签里的全部文字，跨 CDATA 拼接。
fn inner(node: Node) -> String {
    node.descendants().filter(Node::is_text).filter_map(|part| part.text()).collect()
}

impl Feed {
    fn parse(raw: &[u8], host: &str, username: &str) -> Result<Self, SourceError> {
        let text = std::str::from_utf8(raw).map_err(|_| SourceError::Invalid)?;
        let options = ParsingOptions { nodes_limit: MAX_NODES, ..Default::default() };
        let document =
            Document::parse_with_options(text.trim_start_matches('\u{feff}').trim_start(), options)
                .map_err(|_| SourceError::Invalid)?;
        let root = document.root_element();
        let channel = match tag(&root) {
            "feed" => root,
            "rss" | "RDF" => {
                root.children().find(|node| tag(node) == "channel").ok_or(SourceError::Invalid)?
            }
            _ => return Err(SourceError::Invalid),
        };

        let (mut name, mut handles) = (None, HashSet::new());
        for node in channel.children() {
            match tag(&node) {
                "title" => {
                    let title = html::decode(inner(node).trim());
                    handles.extend(HANDLE.captures(&title).map(|found| found[1].to_lowercase()));
                    // Nitter 写作「显示名 / @用户名」。
                    let shown = title.split_once(" / @").map(|(shown, _)| shown.trim().to_owned());
                    name = shown.filter(|shown| !shown.is_empty()).map(|s| s.chars().take(255).collect());
                }
                "link" => {
                    let link = node.attribute("href").map_or_else(|| inner(node), str::to_owned);
                    if let Ok(url) = Url::parse(link.trim())
                        && url.host_str().is_some_and(content::is_x_host)
                        && valid_username(url.path().trim_matches('/'))
                    {
                        handles.insert(url.path().trim_matches('/').to_lowercase());
                    }
                }
                _ => {}
            }
        }
        let username = username.to_lowercase();
        if handles.iter().any(|handle| *handle != username) {
            return Err(SourceError::Invalid);
        }
        let declared = !handles.is_empty();
        let entries =
            channel.children().chain(root.children()).filter(|n| matches!(tag(n), "item" | "entry"));
        let mut seen = HashSet::new();
        let posts: Vec<RawPost> = entries
            .filter_map(|entry| convert(entry, host, &username, declared))
            .filter(|post| seen.insert(post.id.clone()))
            .collect();
        Ok(Self { name, verified: declared || !posts.is_empty(), posts })
    }

    fn since(self, query: &Query) -> Vec<RawPost> {
        let since = query.since_id.as_deref().and_then(id_number);
        let fresh = |post: &RawPost| {
            let new = since.is_none() || post.uses_original_id || id_number(&post.id) > since;
            new && query.start.is_none_or(|start| post.created_at >= Some(start))
        };
        self.posts.into_iter().filter(fresh).collect()
    }
}

/// 从帖子链接里取出作者和帖号。只认 X 自己和这个 RSS 站点的链接。
fn status_link(value: &str, host: &str) -> Option<(Option<String>, String)> {
    let url = Url::parse(value.trim()).ok()?;
    let from = url.host_str()?;
    if !content::is_x_host(from) && from != host {
        return None;
    }
    let path: Vec<_> = url.path_segments()?.collect();
    let at = path.iter().position(|part| matches!(*part, "status" | "statuses"))?;
    let id = path.get(at + 1).filter(|id| id_number(id).is_some())?;
    let name = at.checked_sub(1).map(|at| path[at]).filter(|name| valid_username(name) && *name != "web");
    Some((name.map(str::to_lowercase), (*id).to_owned()))
}

fn convert(entry: Node, host: &str, username: &str, declared: bool) -> Option<RawPost> {
    let (mut target, mut title, mut body, mut created) = (None, String::new(), None::<String>, None);
    let mut enclosures: Vec<(String, String)> = Vec::new();
    for node in entry.children().filter(Node::is_element) {
        match tag(&node) {
            "link" if node.attribute("rel").is_none_or(|rel| rel == "alternate") => {
                let link = node.attribute("href").map_or_else(|| inner(node), str::to_owned);
                target = target.or_else(|| status_link(&link, host));
            }
            "guid" | "id" => target = target.or_else(|| status_link(&inner(node), host)),
            "title" => title = html::decode(inner(node).trim()),
            "pubDate" | "published" | "date" => created = clock::parse_foreign(&inner(node)).or(created),
            "updated" => created = created.or_else(|| clock::parse_foreign(&inner(node))),
            "encoded" | "content" | "description" | "summary" => {
                let text = inner(node);
                if body.as_ref().is_none_or(|known| known.len() < text.len()) {
                    body = Some(text);
                }
            }
            "enclosure" => enclosures.push((
                node.attribute("url").unwrap_or_default().to_owned(),
                node.attribute("type").unwrap_or_default().to_owned(),
            )),
            _ => {}
        }
    }
    let (author, id) = target?;
    let parsed = html::parse(body.as_deref().unwrap_or_default());
    let text = if parsed.text.is_empty() { title.clone() } else { parsed.text };

    let starts = |pattern: &Regex| pattern.is_match(&title) || pattern.is_match(&text);
    let (marked_repost, marked_reply) = (starts(&REPOST), starts(&REPLY));
    let by = REPOSTED_BY.captures(&title).map(|found| found[1].to_lowercase());
    if by.as_deref().is_some_and(|by| by != username) {
        return None;
    }
    let own = author.as_deref().map_or(declared, |author| author == username);
    let repost = by.is_some() || marked_repost;
    // 链接指向别人的帖子，又没说是转帖，就不能确定与这个账号有关。
    if !own && !(repost && (by.is_some() || declared)) {
        return None;
    }

    let mut post = RawPost {
        created_at: Some(created?),
        author: Some(username.to_owned()),
        text,
        uses_original_id: repost && !own,
        ..Default::default()
    };
    if repost {
        post.refs.push((RefKind::Repost, (!own).then(|| id.clone())));
        post.reposted_from = author.filter(|_| !own);
    } else if marked_reply {
        post.refs.push((RefKind::Reply, None));
    }
    let quoted = parsed.links.iter().filter_map(|link| status_link(link, host)).find(|(_, to)| *to != id);
    if let Some((_, quoted)) = quoted {
        post.refs.push((RefKind::Quote, Some(quoted)));
    }
    (post.media, post.unsupported) = media(parsed.media, enclosures, host, &id);
    post.id = id;
    Some(post)
}

/// Nitter 把 X 的图片换成自己的地址，还原成 X 的原始地址。
fn original_media(value: &str, host: &str) -> Option<Url> {
    if let Some(url) = fxtwitter::media_url(value) {
        return Some(url);
    }
    let url = Url::parse(value).ok().filter(|url| url.host_str() == Some(host))?;
    let path = url.path().strip_prefix("/pic/")?;
    let path = path.strip_prefix("orig/").unwrap_or(path);
    let decoded = url::form_urlencoded::parse(format!("p={path}").as_bytes()).next()?.1.into_owned();
    let decoded = decoded.split('?').next()?.trim_start_matches("https://").to_owned();
    fxtwitter::media_url(&format!("https://pbs.twimg.com/{}", decoded.trim_start_matches("pbs.twimg.com/")))
}

fn media(
    found: Vec<html::Embed>,
    enclosures: Vec<(String, String)>,
    host: &str,
    post_id: &str,
) -> (Vec<Media>, bool) {
    let attached = enclosures.into_iter().map(|(url, mime)| html::Embed {
        video: mime.starts_with("video/"),
        url,
        ..Default::default()
    });
    let (mut result, mut unsupported): (Vec<Media>, bool) = (Vec::new(), false);
    for embed in found.into_iter().chain(attached) {
        let Some(url) = original_media(&embed.url, host) else { continue };
        let path = url.path().to_lowercase();
        let video = embed.video || url.host_str() == Some("video.twimg.com");
        // 视频只给了封面或流媒体清单，发不出去，提示去原帖看。
        if path.contains("video_thumb") || (video && !path.ends_with(".mp4")) {
            unsupported = true;
            continue;
        }
        let kind = match video {
            true if path.contains("/tweet_video/") => MediaKind::Gif,
            true => MediaKind::Video,
            false => MediaKind::Photo,
        };
        let url = String::from(url);
        if result.len() < MAX_MEDIA && result.iter().all(|known| known.url != url) {
            let key = format!("rss_{post_id}_{}", result.len());
            let alt = Some(embed.alt).filter(|alt| !alt.trim().is_empty());
            result.push(Media { key, kind, url, width: None, height: None, alt });
        }
    }
    (result, unsupported)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn feed(items: &str) -> Vec<u8> {
        format!(
            r#"<?xml version="1.0"?><rss xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0"><channel>
            <title>小猫 / @little_cat</title><link>https://nitter.example/little_cat</link>{items}</channel></rss>"#
        )
        .into_bytes()
    }

    fn parse(raw: &[u8]) -> Result<Feed, SourceError> {
        Feed::parse(raw, "nitter.example", "little_cat")
    }

    #[test]
    fn 读懂原帖回复转帖和图片() {
        let raw = feed(
            r#"<item><title>早</title><description><![CDATA[<p>早&amp;安<br>第二行</p>
                <img src="https://nitter.example/pic/media%2FAbc.jpg">
                <img src="https://nitter.example/pic/amplify_video_thumb%2F1%2Fimg%2Fx.jpg">]]></description>
                <pubDate>Sat, 26 Dec 2026 01:02:03 GMT</pubDate><guid>https://nitter.example/little_cat/status/11#m</guid></item>
            <item><title>R to @other: 你好</title><pubDate>Sat, 26 Dec 2026 01:02:03 GMT</pubDate>
                <link>https://nitter.example/little_cat/status/12#m</link></item>
            <item><title>RT by @little_cat: 别人的话</title><pubDate>Sat, 26 Dec 2026 01:02:03 GMT</pubDate>
                <link>https://x.com/other/status/5</link></item>
            <item><title>冒充</title><pubDate>Sat, 26 Dec 2026 01:02:03 GMT</pubDate>
                <link>https://x.com/other/status/6</link></item>
            <item><title>外站</title><pubDate>Sat, 26 Dec 2026 01:02:03 GMT</pubDate>
                <link>https://evil.example/little_cat/status/7</link></item>"#,
        );
        let feed = parse(&raw).unwrap();
        assert_eq!((feed.name.as_deref(), feed.verified), (Some("小猫"), true));
        let ids: Vec<_> = feed.posts.iter().map(|post| post.id.as_str()).collect();
        assert_eq!(ids, ["11", "12", "5"]);
        let (first, reply, repost) = (&feed.posts[0], &feed.posts[1], &feed.posts[2]);
        assert_eq!(first.text, "早&安\n第二行");
        assert_eq!(first.media[0].url, "https://pbs.twimg.com/media/Abc.jpg");
        assert!(first.media.len() == 1 && first.unsupported && first.refs.is_empty());
        assert!(reply.has(RefKind::Reply));
        assert_eq!((repost.original_id(), repost.reposted_from.as_deref()), (Some("5"), Some("other")));
    }

    #[test]
    fn 别人的频道和恶意文件一律拒收() {
        let other = String::from_utf8(feed("")).unwrap().replace("@little_cat", "@someone");
        assert!(parse(other.as_bytes()).is_err());
        for bad in [
            "<html><body>服务已暂停</body></html>",
            "<!DOCTYPE rss [<!ENTITY a \"b\">]><rss><channel/></rss>",
            "不是 XML",
        ] {
            assert_eq!(parse(bad.as_bytes()).err(), Some(SourceError::Invalid), "{bad}");
        }
    }

    #[test]
    fn 网址模板要合规() {
        assert!(check_template("http://127.0.0.1:1200/twitter/user/{username}?key=k").is_some());
        for bad in
            ["https://a.example/rss", "https://{username}.example/rss", "ftp://a/{username}", "{username}"]
        {
            assert!(check_template(bad).is_none(), "{bad}");
        }
    }
}
