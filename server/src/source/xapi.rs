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

/// 引用或附件读不到，不代表账号不存在或时间线本身缺帖。
fn expansion_error(error: &Value) -> bool {
    let field = text(&error["parameter"]);
    EXPANSIONS.split(',').any(|name| name == field)
        || matches!(
            field,
            "referenced_tweets.id"
                | "referenced_tweets.id.attachments.media_keys"
                | "referenced_posts"
                | "referenced_posts.id"
        )
}

/// 状态 200 时也可能只带错误说明。认得出是账号的问题才归到账号头上。
fn problem(body: &Value) -> SourceError {
    let mut found = SourceError::Invalid;
    for error in array(&body["errors"]).iter().filter(|error| !expansion_error(error)) {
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
    let meta = &body["meta"];
    // 没有新帖时可以省略 data，但要明确说明结果为零。
    let rows = match body.get("data") {
        Some(Value::Array(rows)) => rows.as_slice(),
        None if meta["result_count"] == 0 => &[],
        _ => return Err(problem(body)),
    };
    let posts: Vec<_> = rows
        .iter()
        .filter_map(|item| {
            let mut post = convert(item, &body["includes"])?;
            post.created_at?;
            post.author = Some(query.username.clone());
            // 纯附件、受限提示和引用也可以单独成帖。完全没有可入库内容的记录算缺口。
            if post.text.trim().is_empty() && post.media.is_empty() {
                let rendered = content::normalize(&post);
                if rendered.text.is_empty() && rendered.media.is_empty() {
                    return None;
                }
            }
            Some(post)
        })
        .collect();

    // 顶层帖子完整时，单独缺少 includes 不影响进度。只有错误的响应不能当作正常空页。
    let failed = match &body["errors"] {
        Value::Null => false,
        Value::Array(errors) => errors.iter().any(|error| posts.is_empty() || !expansion_error(error)),
        _ => true,
    };
    if posts.is_empty() && failed {
        return Err(problem(body));
    }
    let mut truncated = failed
        || posts.len() != rows.len()
        || !meta.is_object()
        || meta.get("result_count").is_some_and(|n| n.as_u64() != Some(rows.len() as u64));
    // 保留可用的下一页。采集员会跨页记住缺口，等完整重读后才前移位置。
    let next = match &meta["next_token"] {
        Value::Null => None,
        Value::String(next) if next.is_empty() => None,
        Value::String(next)
            if next.len() <= 1024
                && next.bytes().all(|b| b.is_ascii_graphic())
                && Some(next) != query.cursor.as_ref() =>
        {
            Some(next.clone())
        }
        _ => {
            truncated = true;
            None
        }
    };
    if truncated && posts.is_empty() && next.is_none() {
        return Err(SourceError::Invalid);
    }
    Ok(Page { posts, next, truncated, partial: false })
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

    fn row(id: &str) -> Value {
        json!({"id": id, "text": format!("帖子{id}"), "created_at": clock::iso(clock::now())})
    }

    #[test]
    fn 顶层帖子有缺口时保留可用帖子和续页() {
        for bad in [json!({"id": "11"}), row("bad"), Value::Null, json!({"id": "11", "created_at": 1})] {
            let body = json!({"data": [row("12"), bad], "meta": {"result_count": 2, "next_token": "a"}});
            let page = parse_timeline(&body, &query()).unwrap();
            assert!(page.truncated, "{body}");
            assert_eq!(page.next.as_deref(), Some("a"));
            assert_eq!(page.posts.len(), 1);
            assert_eq!(page.posts[0].id, "12");
        }
        let body = json!({"data": [null], "meta": {"next_token": "a"}});
        let page = parse_timeline(&body, &query()).unwrap();
        assert!(page.truncated && page.posts.is_empty());
        assert_eq!(page.next.as_deref(), Some("a"));
        let repeated = Query { cursor: page.next, ..query() };
        assert_eq!(parse_timeline(&body, &repeated).unwrap_err(), SourceError::Invalid);
    }

    #[test]
    fn 不把错误响应或损坏的分页信息当作正常末页() {
        for body in [
            json!({"meta": {"result_count": 1}}),
            json!({"data": {}, "meta": {"result_count": 0}}),
            json!({"data": [], "errors": [{"title": "Unknown"}]}),
            json!({"data": [{"id": "11"}], "meta": {"result_count": 1}}),
        ] {
            assert_eq!(parse_timeline(&body, &query()).unwrap_err(), SourceError::Invalid);
        }
        for body in [
            json!({"data": [row("12")], "meta": {"result_count": 2}}),
            json!({"data": [row("12")], "meta": {"next_token": 123}}),
            json!({"data": [row("12")], "errors": [{"title": "backend error"}], "meta": {}}),
        ] {
            let page = parse_timeline(&body, &query()).unwrap();
            assert!(page.truncated && page.next.is_none() && page.posts.len() == 1, "{body}");
        }
        for body in [json!({"meta": {"result_count": 0}}), json!({"data": [], "meta": {}})] {
            let page = parse_timeline(&body, &query()).unwrap();
            assert!(!page.truncated && page.posts.is_empty());
        }
    }

    #[test]
    fn 引用内容不完整不等于时间线缺帖() {
        let mut post = row("12");
        post["referenced_tweets"] = json!([{"type": "quoted", "id": "5"}]);
        let body = json!({
            "data": [post], "meta": {"result_count": 1},
            "includes": {"tweets": [{"id": "6", "text": "没有时间戳"}]},
            "errors": [{"parameter": "referenced_tweets.id", "resource_id": "5",
                        "type": "https://api.x.com/2/problems/resource-not-found"}],
        });
        let page = parse_timeline(&body, &query()).unwrap();
        assert!(!page.truncated && page.posts.len() == 1);
        let only_error = json!({"errors": body["errors"], "meta": {"result_count": 0}});
        assert_eq!(parse_timeline(&only_error, &query()).unwrap_err(), SourceError::Invalid);
    }

    #[tokio::test]
    async fn 跨轮续页也不会越过缺口且恢复后只补一次() {
        use crate::{collector::Collector, demo::World};
        use std::{
            sync::{Arc, Mutex},
            time::Duration,
        };

        struct Feed(Mutex<std::vec::IntoIter<(Option<&'static str>, Value)>>);

        impl PostSource for Feed {
            fn lookup<'a>(&'a self, _: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
                unreachable!()
            }

            fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
                Box::pin(async move {
                    let (cursor, body) = self.0.lock().unwrap().next().unwrap();
                    assert_eq!(query.cursor.as_deref(), cursor);
                    parse_timeline(&body, query)
                })
            }
        }

        let world = World::new(true, false).unwrap();
        world.set_up().await.unwrap();
        let replies = vec![
            (None, json!({"data": [row("10")], "meta": {}})),
            (None, json!({"data": [row("15"), {"id": "14"}], "meta": {"next_token": "a"}})),
            (Some("a"), json!({"data": [row("13")], "meta": {"next_token": "b"}})),
            (Some("b"), json!({"data": [row("12")], "meta": {"next_token": "c"}})),
            (Some("c"), json!({"data": [row("11")], "meta": {}})),
            (None, json!({"data": [row("15"), row("14"), row("13"), row("12"), row("11")], "meta": {}})),
        ];
        let feed = Arc::new(Feed(Mutex::new(replies.into_iter())));
        let collector = Collector::new(world.store.clone(), feed, Duration::ZERO);
        let status = || -> (String, Option<String>) {
            world
                .store
                .read(|db| {
                    let sql = "SELECT last_seen_post_id, collection_issue FROM workspace_x_sources";
                    Ok(db.query_row(sql, [], |r| Ok((r.get(0)?, r.get(1)?)))?)
                })
                .unwrap()
        };
        assert_eq!(collector.run_once().await.unwrap(), 1);
        assert_eq!(collector.run_once().await.unwrap(), 3);
        assert_eq!(status().0, "10");
        assert_eq!(collector.run_once().await.unwrap(), 1);
        assert_eq!(status(), ("10".into(), Some("history_gap".into())));
        world.worker.run_due(50).await.unwrap();
        assert_eq!(world.channel_calls().len(), 5);
        assert_eq!(collector.run_once().await.unwrap(), 1);
        assert_eq!(status(), ("15".into(), None));
        world.worker.run_due(50).await.unwrap();
        let sent = world.channel_calls();
        assert_eq!(sent.len(), 6);
        assert!(sent[5].text().starts_with("帖子14"));
    }
}
