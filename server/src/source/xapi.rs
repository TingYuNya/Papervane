//! X 官方接口 v2。需要自己的密钥，按读到的条数计费，只在主来源出错时使用。
//!
//! 字段见 https://docs.x.com/x-api/users/get-posts 。为了少花钱，不请求另计费用的用户资料，
//! 被转发和引用的作者从正文与链接里认。

use std::sync::atomic::{AtomicBool, Ordering};

use reqwest::{Client, StatusCode, header};
use serde_json::Value;
use url::Url;

use super::{
    Article, Link, Media, MediaKind, Page, Poll, PostSource, Query, RawPost, RefKind, SourceError, XUser,
    content, fxtwitter, http, id_number,
    json::{array, clean, first, number_id, stamp, text, truthy},
    valid_username,
};
use crate::{Fut, clock, config::Secret};

pub const BASE: &str = "https://api.x.com";
const PAGE_SIZE: &str = "100";

const FIELDS: &str = "article,attachments,community_id,conversation_id,created_at,entities,id,\
    paid_partnership,possibly_sensitive,text,withheld";
const EXPANSIONS: &str =
    "article.cover_media,article.media_entities,attachments.media_keys,attachments.poll_ids";

pub struct XApi {
    client: Client,
    base: String,
    token: Secret,
    /// 官方正在把字段名里的 tweet 改成 post，两种写法并存。新写法被拒后改用旧写法。
    legacy_names: AtomicBool,
}

impl XApi {
    pub fn new(token: Secret, base: &str) -> reqwest::Result<Self> {
        Ok(Self {
            client: http::client()?,
            base: base.to_owned(),
            token,
            legacy_names: AtomicBool::new(false),
        })
    }

    async fn json(&self, path: &str, query: &[(&str, &str)]) -> Result<(StatusCode, Value), SourceError> {
        let query = url::form_urlencoded::Serializer::new(String::new()).extend_pairs(query).finish();
        let request = self
            .client
            .get(format!("{}{path}?{query}", self.base))
            .header(header::ACCEPT, "application/json")
            .header(header::AUTHORIZATION, format!("Bearer {}", self.token.expose()));
        let answer = http::fetch(request).await?;
        let body: Value = serde_json::from_slice(&answer.body).unwrap_or_default();
        let exhausted = ["title", "type"].iter().any(|key| {
            let value = text(&body[key]).to_lowercase();
            value.contains("usagecap") || value.contains("usage-cap") || value.contains("credits")
        });
        match answer.status {
            StatusCode::OK if body.is_object() => Ok((answer.status, body)),
            StatusCode::OK => Err(SourceError::Invalid),
            StatusCode::BAD_REQUEST => Ok((answer.status, body)),
            StatusCode::UNAUTHORIZED | StatusCode::PAYMENT_REQUIRED | StatusCode::FORBIDDEN => {
                Err(SourceError::Unauthorized)
            }
            StatusCode::TOO_MANY_REQUESTS if exhausted => Err(SourceError::Unauthorized),
            StatusCode::TOO_MANY_REQUESTS => Err(SourceError::RateLimited(answer.retry_after)),
            _ => Err(SourceError::Network),
        }
    }

    async fn page(&self, query: &Query, legacy: bool) -> Result<(StatusCode, Value), SourceError> {
        let start = query.start.map(clock::iso).unwrap_or_default();
        let (fields, expansions) = if legacy {
            ("tweet.fields", "referenced_tweets.id,referenced_tweets.id.attachments.media_keys")
        } else {
            ("post.fields", "referenced_posts")
        };
        let extra = if legacy {
            "edit_history_tweet_ids,note_tweet,referenced_tweets"
        } else {
            "note_post,article_title"
        };
        let (fields_value, expansions) = (format!("{FIELDS},{extra}"), format!("{EXPANSIONS},{expansions}"));
        let mut parts = vec![
            ("max_results", PAGE_SIZE),
            (fields, &fields_value),
            ("expansions", &expansions),
            ("media.fields", "alt_text,height,media_key,type,url,variants,width"),
            ("poll.fields", "end_datetime,id,options,voting_status"),
        ];
        match &query.since_id {
            Some(since) => parts.push(("since_id", since)),
            None if !start.is_empty() => parts.push(("start_time", &start)),
            None => {}
        }
        if let Some(cursor) = &query.cursor {
            parts.push(("pagination_token", cursor));
        }
        self.json(&format!("/2/users/{}/tweets", query.user_id), &parts).await
    }
}

impl PostSource for XApi {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
        Box::pin(async move {
            if !valid_username(username) {
                return Err(SourceError::NotFound);
            }
            let path = format!("/2/users/by/username/{username}");
            let fields = [("user.fields", "id,name,profile_image_url,protected,username")];
            match self.json(&path, &fields).await? {
                (StatusCode::OK, body) => parse_user(&body, username),
                _ => Err(SourceError::Invalid),
            }
        })
    }

    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
        Box::pin(async move {
            if id_number(&query.user_id).is_none() {
                return Err(SourceError::Invalid);
            }
            let legacy = self.legacy_names.load(Ordering::Relaxed);
            let mut answer = self.page(query, legacy).await?;
            if answer.0 == StatusCode::BAD_REQUEST && !legacy {
                answer = self.page(query, true).await?;
                self.legacy_names.store(answer.0 == StatusCode::OK, Ordering::Relaxed);
            }
            if answer.0 != StatusCode::OK {
                return Err(SourceError::Invalid);
            }
            parse_timeline(&answer.1, query)
        })
    }
}

/// 状态 200 时也可能只带错误说明。认得出是账号的问题才归到账号头上。
fn problem(body: &Value) -> SourceError {
    let mut found = SourceError::Invalid;
    for error in array(&body["errors"]) {
        let kind = format!("{} {}", text(&error["type"]), text(&error["title"])).to_lowercase();
        if kind.contains("not-found") || kind.contains("not found") {
            found = SourceError::NotFound;
        } else if kind.contains("not-authorized")
            || kind.contains("authorization")
            || kind.contains("forbidden")
        {
            return SourceError::Denied;
        }
    }
    found
}

fn parse_user(body: &Value, expected: &str) -> Result<XUser, SourceError> {
    let user = &body["data"];
    if !user.is_object() {
        return Err(problem(body));
    }
    if user["protected"] == true {
        return Err(SourceError::Denied);
    }
    let id = number_id(&user["id"]).ok_or(SourceError::Invalid)?;
    if !text(&user["username"]).eq_ignore_ascii_case(expected) {
        return Err(SourceError::Invalid);
    }
    let name: String = clean(&user["name"]).trim().chars().take(255).collect();
    let avatar = text(&user["profile_image_url"]);
    Ok(XUser {
        id,
        name: if name.is_empty() { expected.to_owned() } else { name },
        username: expected.to_lowercase(),
        avatar: avatar.starts_with("https://pbs.twimg.com/profile_images/").then(|| avatar.to_owned()),
    })
}

fn parse_timeline(body: &Value, query: &Query) -> Result<Page, SourceError> {
    // 没有新帖时整个 data 字段都不出现，但一定有 meta。
    if !body["data"].is_array() && (truthy(&body["errors"]) || !body["meta"].is_object()) {
        return Err(problem(body));
    }
    let posts = array(&body["data"]).iter().filter_map(|item| {
        let mut post = convert(item, &body["includes"])?;
        post.author = Some(query.username.clone());
        post.created_at.is_some().then_some(post)
    });
    let next = text(&body["meta"]["next_token"]);
    let valid = next.len() <= 1024
        && next.bytes().all(|b| b.is_ascii_graphic())
        && Some(next) != query.cursor.as_deref();
    Ok(Page {
        posts: posts.collect(),
        next: (valid && !next.is_empty()).then(|| next.to_owned()),
        truncated: !valid,
        partial: false,
    })
}

fn convert(item: &Value, includes: &Value) -> Option<RawPost> {
    let mut post = convert_one(item, includes)?;
    for (_, target) in &post.refs {
        let pool = array(first(includes, &["posts", "tweets"]));
        let child = pool.iter().find(|child| number_id(&child["id"]) == *target && target.is_some());
        if let Some(mut child) = child.and_then(|child| convert_one(child, includes)) {
            // 原帖作者只能从「RT @某人」和引用链接里认。
            child.author = post.links.iter().find_map(|link| author_in_link(link, &child.id));
            post.nested.push(child);
        }
    }
    if post.has(RefKind::Repost) {
        post.reposted_from = retweeted_name(&post.text);
        if let Some(child) = post.nested.first_mut() {
            child.author = child.author.take().or_else(|| post.reposted_from.clone());
        }
    }
    Some(post)
}

fn convert_one(item: &Value, includes: &Value) -> Option<RawPost> {
    let id = number_id(&item["id"])?;
    let note = first(item, &["note_post", "note_tweet"]);
    let body = if text(&note["text"]).is_empty() { clean(&item["text"]) } else { clean(&note["text"]) };
    let refs = array(first(item, &["referenced_posts", "referenced_tweets"])).iter().filter_map(|known| {
        let kind = match text(&known["type"]) {
            "replied_to" => RefKind::Reply,
            "quoted" => RefKind::Quote,
            "retweeted" | "reposted" => RefKind::Repost,
            _ => return None,
        };
        Some((kind, number_id(&known["id"])))
    });
    let refs: Vec<_> = refs.collect();
    let (media, unsupported) = media(item, includes);
    let replying = refs.iter().any(|(kind, _)| *kind == RefKind::Reply);
    Some(RawPost {
        created_at: stamp(&item["created_at"]),
        replying_to: replying.then(|| leading_mention(&body)).flatten(),
        conversation_id: number_id(&item["conversation_id"]),
        community_id: number_id(&item["community_id"]),
        restricted: item["possibly_sensitive"] == true || truthy(&item["withheld"]),
        paid: item["paid_partnership"] == true,
        article: article(item),
        poll: poll(item, includes),
        unsupported,
        edits: array(first(item, &["edit_history_post_ids", "edit_history_tweet_ids"]))
            .iter()
            .filter_map(number_id)
            .collect(),
        links: links(item, note, &body),
        // 官方接口把这三个符号转义了，其他来源没有。
        text: body.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"),
        refs,
        media,
        id,
        ..Default::default()
    })
}

fn retweeted_name(body: &str) -> Option<String> {
    let (name, _) = body.strip_prefix("RT @")?.split_once(':')?;
    valid_username(name).then(|| name.to_owned())
}

fn leading_mention(body: &str) -> Option<String> {
    let name = body.strip_prefix('@')?.split_whitespace().next()?;
    valid_username(name).then(|| name.to_owned())
}

fn author_in_link(link: &Link, id: &str) -> Option<String> {
    let url = Url::parse(link.expanded.as_deref()?).ok()?;
    let mut path = url.path_segments()?;
    let name = path.next()?.to_owned();
    let matches = path.next() == Some("status") && path.next() == Some(id);
    (matches && content::is_x_host(url.host_str()?) && valid_username(&name)).then_some(name)
}

fn article(item: &Value) -> Option<Article> {
    let value = &item["article"];
    let title = [clean(&value["title"]), clean(&item["article_title"])].into_iter().find(|t| !t.is_empty());
    let body = [clean(&value["plain_text"]), clean(&value["text"]), clean(&value["preview_text"])];
    let body = body.into_iter().find(|t| !t.trim().is_empty());
    (truthy(value) || title.is_some())
        .then(|| Article { title: title.unwrap_or_default(), body: body.unwrap_or_default() })
}

fn poll(item: &Value, includes: &Value) -> Option<Poll> {
    let id = array(&item["attachments"]["poll_ids"]).first()?;
    let value = array(&includes["polls"]).iter().find(|poll| poll["id"] == *id).unwrap_or(&Value::Null);
    let options = array(&value["options"]).iter().take(8);
    Some(Poll {
        options: options.map(|choice| (clean(&choice["label"]), choice["votes"].as_u64())).collect(),
        ends_at: stamp(&value["end_datetime"]),
        closed: match text(&value["voting_status"]) {
            "open" => Some(false),
            "closed" => Some(true),
            _ => None,
        },
    })
}

fn links(item: &Value, note: &Value, body: &str) -> Vec<Link> {
    let known = content::short_links(body);
    let mut found: Vec<Link> = Vec::new();
    for entry in [note, item].into_iter().flat_map(|block| array(&block["entities"]["urls"])) {
        let short = text(&entry["url"]);
        if !known.contains(short) || found.iter().any(|link| link.short == short) {
            continue;
        }
        let media_key = text(&entry["media_key"]);
        found.push(Link {
            short: short.to_owned(),
            expanded: content::web_link(text(&entry["expanded_url"])),
            media_key: (!media_key.is_empty()).then(|| media_key.to_owned()),
            title: clean(&entry["title"]),
            description: clean(&entry["description"]),
        });
    }
    found
}

fn media(item: &Value, includes: &Value) -> (Vec<Media>, bool) {
    let article = &item["article"];
    let keys = array(&item["attachments"]["media_keys"])
        .iter()
        .chain([&article["cover_media"]])
        .chain(array(&article["media_entities"]))
        .map(text)
        .filter(|key| !key.is_empty());
    let (mut result, mut unsupported): (Vec<Media>, bool) = (Vec::new(), false);
    for key in keys {
        if result.iter().any(|known| known.key == key) {
            continue;
        }
        let entry = array(&includes["media"]).iter().find(|entry| entry["media_key"] == *key);
        let entry = entry.unwrap_or(&Value::Null);
        let direct = fxtwitter::media_url(text(&entry["url"]));
        let (kind, url) = match text(&entry["type"]) {
            "photo" => (MediaKind::Photo, direct),
            "video" => (MediaKind::Video, fxtwitter::playable(entry, direct.as_ref(), false)),
            "animated_gif" => (MediaKind::Gif, fxtwitter::playable(entry, direct.as_ref(), true)),
            _ => (MediaKind::Photo, None),
        };
        let Some(url) = url else {
            unsupported = true;
            continue;
        };
        let alt = clean(&entry["alt_text"]);
        let size = |key: &str| entry[key].as_i64().filter(|v| (1..=i32::MAX as i64).contains(v));
        result.push(Media {
            key: key.chars().take(64).collect(),
            kind,
            url: url.into(),
            width: size("width"),
            height: size("height"),
            alt: (!alt.trim().is_empty()).then(|| alt.trim().chars().take(4096).collect()),
        });
    }
    (result, unsupported)
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn query() -> Query {
        Query {
            user_id: "7".into(),
            username: "nasa".into(),
            since_id: Some("9".into()),
            start: None,
            cursor: None,
        }
    }

    #[test]
    fn 新旧两种字段名都读得懂() {
        for (refs, note, posts) in
            [("referenced_posts", "note_post", "posts"), ("referenced_tweets", "note_tweet", "tweets")]
        {
            let body = json!({
                "data": [{
                    "id": "12", "text": "短…", "created_at": "2026-12-26T01:02:03.000Z",
                    note: {"text": "长文 &amp; 引用 https://t.co/q"},
                    refs: [{"type": "quoted", "id": "5"}],
                    "attachments": {"media_keys": ["3_1", "7_2"]},
                    "entities": {"urls": [{"url": "https://t.co/q", "expanded_url": "https://x.com/other/status/5"}]},
                }],
                "includes": {
                    posts: [{"id": "5", "text": "被引用"}],
                    "media": [
                        {"media_key": "3_1", "type": "photo", "url": "https://pbs.twimg.com/media/a.jpg"},
                        {"media_key": "7_2", "type": "video", "variants": [
                            {"content_type": "video/mp4", "bit_rate": 1, "url": "https://video.twimg.com/low.mp4"},
                            {"content_type": "video/mp4", "bit_rate": 9, "url": "https://video.twimg.com/high.mp4"},
                        ]},
                    ],
                },
                "meta": {"next_token": "abc"},
            });
            let page = parse_timeline(&body, &query()).unwrap();
            let post = &page.posts[0];
            assert_eq!(page.next.as_deref(), Some("abc"));
            assert!(post.has(RefKind::Quote) && post.text.starts_with("长文 & 引用"));
            assert_eq!(post.nested[0].author.as_deref(), Some("other"));
            assert_eq!(post.media[1].url, "https://video.twimg.com/high.mp4");
        }
    }

    #[test]
    fn 转帖用原帖的完整正文() {
        let body = json!({
            "data": [{"id": "20", "text": "RT @other: 开头…", "created_at": "2026-12-26T01:02:03Z",
                      "referenced_tweets": [{"type": "retweeted", "id": "5"}]}],
            "includes": {"tweets": [{"id": "5", "text": "开头和结尾"}]},
            "meta": {},
        });
        let page = parse_timeline(&body, &query()).unwrap();
        assert_eq!((page.posts[0].original_id(), page.posts[0].uses_original_id), (Some("5"), false));
        let text = content::normalize(&page.posts[0]).text;
        assert!(text.contains("转帖 @other") && text.contains("开头和结尾"), "{text}");
    }

    #[test]
    fn 分清账号的问题和接口的问题() {
        let error =
            |kind: &str| json!({"errors": [{"type": format!("https://api.x.com/2/problems/{kind}")}]});
        let parse = |body: Value| parse_timeline(&body, &query()).unwrap_err();
        assert_eq!(parse(error("resource-not-found")), SourceError::NotFound);
        assert_eq!(parse(error("not-authorized-for-resource")), SourceError::Denied);
        assert_eq!(parse(error("other")), SourceError::Invalid);
        assert_eq!(parse(json!({})), SourceError::Invalid);
        assert!(parse_timeline(&json!({"meta": {"result_count": 0}}), &query()).unwrap().posts.is_empty());
        assert_eq!(parse_user(&error("resource-not-found"), "nasa").unwrap_err(), SourceError::NotFound);
    }
}
