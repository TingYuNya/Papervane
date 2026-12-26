//! FxTwitter 公开接口（https://github.com/FxEmbed/FxEmbed ，MIT）。免费，无需密钥。
//!
//! 接口字段经常增减，这里只取认得的，认不出的附件标记为「去原帖看」，单条坏数据跳过，不影响整页。

use std::collections::{HashMap, HashSet};

use reqwest::{Client, StatusCode, header::ACCEPT};
use serde_json::Value;
use url::Url;

use super::{
    Article, Card, Link, Media, MediaKind, Page, Poll, PostSource, Query, RawPost, RefKind, SourceError,
    XUser, content, http, id_number,
    json::{array, clean, first, number_id, stamp, text, truthy},
    valid_username,
};
use crate::{Fut, clock, clock::Stamp};

const MAX_DEPTH: usize = 3;
const MAX_MEDIA: usize = 64;

pub struct FxTwitter {
    client: Client,
    base: String,
}

impl FxTwitter {
    pub fn new(base: &str) -> reqwest::Result<Self> {
        Ok(Self { client: http::client()?, base: base.to_owned() })
    }

    async fn json(&self, path: &str) -> Result<Value, SourceError> {
        let request = self.client.get(format!("{}{path}", self.base)).header(ACCEPT, "application/json");
        let answer = http::fetch(request).await?;
        match parse_payload(&answer.body) {
            Err(SourceError::RateLimited(None)) => Err(SourceError::RateLimited(answer.retry_after)),
            // 正文说得清就以正文为准。只有状态码时，404 和 403 可能来自中间的网关，不能算在账号头上。
            Ok(_) | Err(SourceError::Invalid) if answer.status != StatusCode::OK => {
                Err(match answer.status {
                    StatusCode::TOO_MANY_REQUESTS => SourceError::RateLimited(answer.retry_after),
                    _ => SourceError::Network,
                })
            }
            result => result,
        }
    }

    async fn profile(&self, username: &str) -> Result<XUser, SourceError> {
        parse_user(&self.json(&format!("/2/profile/{username}")).await?, username)
    }

    /// 时间线说「没有这个账号」时再查一次资料。这个接口的时间线常把正常账号误报成不存在，资料则可靠得多。
    async fn confirm_missing(&self, query: &Query) -> SourceError {
        match self.profile(&query.username).await {
            // 用户名换了主人，原来的账号确实找不到了。
            Ok(user) if id_number(&query.user_id).is_some() && user.id != query.user_id => {
                SourceError::NotFound
            }
            Ok(_) => SourceError::Network,
            Err(error @ (SourceError::NotFound | SourceError::Denied)) => error,
            Err(_) => SourceError::Network,
        }
    }
}

impl PostSource for FxTwitter {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
        Box::pin(async move {
            if !valid_username(username) {
                return Err(SourceError::NotFound);
            }
            match self.profile(username).await {
                // 换老接口再问一次，两边都说没有才算没有。
                Err(SourceError::NotFound) => {
                    parse_user(&self.json(&format!("/{username}")).await?, username)
                }
                result => result,
            }
        })
    }

    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
        Box::pin(async move {
            if !valid_username(&query.username) {
                return Err(SourceError::Invalid);
            }
            let mut path = format!("/2/profile/{}/statuses?with_replies=1", query.username);
            if let Some(cursor) = &query.cursor {
                path.push_str("&cursor=");
                path.extend(url::form_urlencoded::byte_serialize(cursor.as_bytes()));
            }
            match self.json(&path).await {
                Ok(payload) => parse_timeline(&payload, query),
                Err(SourceError::NotFound) => Err(self.confirm_missing(query).await),
                Err(error) => Err(error),
            }
        })
    }
}

fn parse_payload(raw: &[u8]) -> Result<Value, SourceError> {
    let value: Value = serde_json::from_slice(raw)
        // 有的帖子把表情截成半个，标准解析会拒收整页。补好后再试一次。
        .or_else(|_| serde_json::from_str(&repair_surrogates(&String::from_utf8_lossy(raw))))
        .map_err(|_| SourceError::Invalid)?;
    if !value.is_object() {
        return Err(SourceError::Invalid);
    }
    match value["code"].as_i64() {
        Some(404) if matches!(text(&value["reason"]), "protected" | "private" | "suspended" | "blocked") => {
            Err(SourceError::Denied)
        }
        Some(404) => Err(SourceError::NotFound),
        Some(401 | 403) => Err(SourceError::Denied),
        Some(429) => Err(SourceError::RateLimited(None)),
        Some(400..) => Err(SourceError::Network),
        _ => Ok(value),
    }
}

/// 把落单的代理项转义（如 `\ud83d` 后面没有另一半）换成替代字符。
fn repair_surrogates(raw: &str) -> String {
    let unit = |at: usize| -> Option<u32> {
        let hex = raw.get(at..at + 6)?.strip_prefix("\\u")?;
        u32::from_str_radix(hex, 16).ok()
    };
    let mut fixed = String::with_capacity(raw.len());
    let mut at = 0;
    while at < raw.len() {
        let width = match unit(at) {
            Some(0xD800..=0xDBFF) if matches!(unit(at + 6), Some(0xDC00..=0xDFFF)) => 12,
            Some(0xD800..=0xDFFF) => {
                fixed.push('\u{fffd}');
                at += 6;
                continue;
            }
            // 反斜杠要连同后一个字符一起搬，避免把「\\u」误认成转义。
            _ if raw[at..].starts_with('\\') => 1 + raw[at + 1..].chars().next().map_or(0, char::len_utf8),
            _ => raw[at..].chars().next().map_or(1, char::len_utf8),
        };
        fixed.push_str(&raw[at..at + width]);
        at += width;
    }
    fixed
}

fn parse_user(payload: &Value, expected: &str) -> Result<XUser, SourceError> {
    let user = &payload["user"];
    if !user.is_object() {
        return Err(SourceError::Invalid);
    }
    if user["protected"] == true {
        return Err(SourceError::Denied);
    }
    let id = number_id(&user["id"]).ok_or(SourceError::Invalid)?;
    let username =
        actor_name(user).filter(|n| n.eq_ignore_ascii_case(expected)).ok_or(SourceError::Invalid)?;
    let name: String = text(&user["name"]).replace('\0', "").trim().chars().take(255).collect();
    let avatar = text(first(user, &["avatar_url", "profile_image_url"]));
    Ok(XUser {
        id,
        name: if name.is_empty() { username.clone() } else { name },
        username: username.to_lowercase(),
        avatar: avatar.starts_with("https://pbs.twimg.com/profile_images/").then(|| avatar.to_owned()),
    })
}

fn parse_timeline(payload: &Value, query: &Query) -> Result<Page, SourceError> {
    let rows = ["statuses", "results", "tweets"].iter().find_map(|key| payload.get(key));
    let rows = rows.and_then(Value::as_array).ok_or(SourceError::Invalid)?;
    // 「串文」会把几条帖子包成一组，其中的旧帖只是上下文。
    let items = rows.iter().flat_map(|row| match row["statuses"].as_array() {
        Some(members) if row["type"] == "thread" => members.iter().map(|m| (m, true)).collect(),
        _ => vec![(row, false)],
    });

    let since = query.since_id.as_deref().and_then(id_number);
    let mut page = Page::default();
    let mut seen = HashMap::<String, usize>::new();
    let mut reached = false;
    for (item, in_thread) in items {
        let Some(id) = number_id(&item["id"]) else { continue };
        if !belongs_to(item, query) {
            continue;
        }
        let context = in_thread || ["pinned", "is_pinned", "pinned_tweet"].iter().any(|k| truthy(&item[k]));
        // 遇到比上次更旧的普通帖，说明这一页已经读到头。置顶、串文和转帖不能当作依据。
        let boundary = !context && !is_repost(item);
        let old = since.is_some_and(|since| id_number(&id).is_some_and(|id| id <= since));
        if old && (context || reposter(item).is_none()) {
            reached |= boundary;
            continue;
        }
        let Some(created) = created_at(item) else { continue };
        if query.start.is_some_and(|start| created < start) {
            reached |= boundary;
            continue;
        }
        let mut post = convert(item, &id, 0);
        post.created_at = Some(created);
        if old && !post.uses_original_id {
            continue;
        }
        if let Some(&index) = seen.get(&id) {
            fill_duplicate(&mut page.posts[index], post);
            continue;
        }
        if !old {
            // 后面又出现新帖，前面那条旧帖多半是没标明的置顶。
            reached = false;
        }
        seen.insert(id, page.posts.len());
        page.posts.push(post);
    }

    if reached || payload["cursor"].is_null() {
        return Ok(page);
    }
    match &payload["cursor"]["bottom"] {
        Value::Null => {}
        Value::String(next) if next.is_empty() => {}
        Value::String(next)
            if next.len() <= 1024
                && next.bytes().all(|b| b.is_ascii_graphic())
                && Some(next) != query.cursor.as_ref() =>
        {
            page.next = Some(next.clone());
        }
        _ => page.truncated = true,
    }
    Ok(page)
}

/// 串文里的空壳可能先于完整帖出现。两条都已核对作者，受限标记只能增加。
fn fill_duplicate(known: &mut RawPost, post: RawPost) {
    let incoming = content::normalize(&post);
    if incoming.restricted {
        known.restricted = true;
        return;
    }
    // 转帖可能借用原帖编号，不能只凭编号把另一种身份的内容补进来。
    if known.uses_original_id != post.uses_original_id
        || known.reposted_from != post.reposted_from
        || known.has(RefKind::Repost) != post.has(RefKind::Repost)
        || (!known.refs.is_empty() && known.refs != post.refs)
        || (incoming.text.is_empty() && incoming.media.is_empty())
    {
        return;
    }
    let current = content::normalize(known);
    if current.text.is_empty() && current.media.is_empty() {
        *known = post;
    }
}

// ---- 身份核对 ----

/// 转帖看转发者，其他看作者。编号和用户名只要给了就必须都对得上。
fn belongs_to(item: &Value, query: &Query) -> bool {
    let matches = |actor: &Value| {
        if !actor.is_object() || actor["protected"] == true {
            return false;
        }
        let id = number_id(&actor["id"]);
        if !actor["id"].is_null() && id.is_none() {
            return false;
        }
        let name = actor_name(actor).map(|name| name.eq_ignore_ascii_case(&query.username));
        let named = truthy(first(actor, &["screen_name", "username"]));
        if named && name != Some(true) {
            return false;
        }
        match id {
            Some(id) if !query.user_id.starts_with("rss:") => id == query.user_id,
            _ => name == Some(true),
        }
    };
    if unavailable(item) {
        return false;
    }
    let reposters: Vec<_> =
        ["reposted_by", "retweeted_by"].iter().map(|key| &item[key]).filter(|v| !v.is_null()).collect();
    if reposters.is_empty() { matches(&item["author"]) } else { reposters.into_iter().all(matches) }
}

fn reposter(item: &Value) -> Option<&Value> {
    ["reposted_by", "retweeted_by"].iter().map(|key| &item[key]).find(|v| !v.is_null())
}

fn unavailable(item: &Value) -> bool {
    item["type"] == "tombstone"
        || truthy(&item["withheld"])
        || item["deleted"] == true
        || item["author"]["protected"] == true
}

fn is_repost(item: &Value) -> bool {
    references(item, &post_text(item)).iter().any(|(kind, _)| *kind == RefKind::Repost)
}

// ---- 单条转换 ----

fn convert(post: &Value, id: &str, depth: usize) -> RawPost {
    let body = post_text(post);
    let actor = reposter(post).unwrap_or(&post["author"]);
    let repost = first(post, &["retweet", "retweeted_status", "retweeted_tweet"]);
    let quote = first(post, &["quote", "quoted_status", "quoted_tweet"]);
    let reply_status = first(&post["replying_to"], &["status"]);
    let refs = references(post, &body);
    let reposts: Vec<_> = refs.iter().filter(|(kind, _)| *kind == RefKind::Repost).collect();
    let uses_original_id = reposter(post).is_some()
        && !reposts.is_empty()
        && reposts.iter().all(|(_, to)| to.as_deref() == Some(id));
    let (media, mut unsupported) = media(post, id);
    let card = card(post);
    let has_card =
        post["card"].as_object().is_some_and(|c| !c.is_empty()) || truthy(&post["media"]["external"]);
    unsupported |= card.is_none() && has_card;

    let mut result = RawPost {
        id: id.to_owned(),
        created_at: created_at(post),
        author: actor_name(actor),
        reposted_from: reposter(post).and_then(|_| actor_name(&post["author"])),
        replying_to: actor_name(&post["replying_to"]),
        conversation_id: number_id(&post["conversation_id"]),
        community_id: number_id(&post["community_id"]),
        community_note: clean(&post["community_note"]["text"]),
        restricted: restricted(post) || unavailable(repost),
        paid: post["paid_partnership"] == true,
        article: post["article"].as_object().filter(|a| !a.is_empty()).map(|_| article(&post["article"])),
        poll: post["poll"].as_object().filter(|p| !p.is_empty()).map(|_| poll(&post["poll"])),
        card,
        unsupported,
        edits: array(&post["edit_history_tweet_ids"]).iter().filter_map(number_id).collect(),
        refs,
        uses_original_id,
        links: links(post, &body, &media),
        media,
        text: body,
        nested: Vec::new(),
    };
    if depth < MAX_DEPTH {
        for child in [repost, quote, &post["replying_to_status"], reply_status] {
            let Some(child_id) = number_id(&child["id"]) else { continue };
            if child_id != id && !unavailable(child) && result.nested.iter().all(|n| n.id != child_id) {
                result.nested.push(convert(child, &child_id, depth + 1));
            }
        }
    }
    result
}

/// 任何一层标了敏感、受保护或仅订阅者可见，就整条按受限处理。
fn restricted(post: &Value) -> bool {
    let hidden = |value: &Value| {
        let one = |item: &Value| {
            item.is_object()
                && (unavailable(item)
                    || [
                        "protected",
                        "possibly_sensitive",
                        "subscribers_only",
                        "is_subscriber_only",
                        "super_followers_only",
                    ]
                    .iter()
                    .any(|flag| item[flag] == true))
        };
        value.as_array().map_or_else(|| one(value), |items| items.iter().any(one))
    };
    let parts: [(&str, &[&str]); 6] = [
        ("media", &["all", "photos", "videos", "gifs", "audio", "voice", "broadcast", "external"]),
        ("article", &["cover_media", "media_entities"]),
        ("card", &["image"]),
        ("poll", &[]),
        ("community_note", &[]),
        ("note_tweet", &[]),
    ];
    hidden(post)
        || truthy(&post["author"]["withheld"])
        || parts.iter().any(|(key, fields)| {
            hidden(&post[key])
                || (post[key].is_object() && fields.iter().any(|field| hidden(&post[key][field])))
        })
}

/// 同一条正文可能出现在几个字段里，取去掉短链后最长的那份。
fn post_text(item: &Value) -> String {
    let raw = &item["raw_text"];
    let raw = if raw.is_object() { &raw["text"] } else { raw };
    let size = |value: &str| content::strip_short_links(value).trim().chars().count();
    let mut chosen = text(&item["text"]);
    for (candidate, ties) in
        [(text(raw), false), (text(&item["note_tweet"]["text"]), true), (text(&item["full_text"]), false)]
    {
        if candidate.is_empty() {
            continue;
        }
        let (new, old) = (size(candidate), size(chosen));
        if chosen.is_empty() || new > old || (ties && new == old) {
            chosen = candidate;
        }
    }
    chosen.replace('\0', "")
}

fn references(item: &Value, body: &str) -> Vec<(RefKind, Option<String>)> {
    let mut refs: Vec<(RefKind, Option<String>)> = Vec::new();
    let mut add = |kind: RefKind, id: &Value| {
        let entry = (kind, number_id(id));
        if !refs.contains(&entry) {
            refs.push(entry);
        }
    };
    for known in array(&item["referenced_tweets"]) {
        match text(&known["type"]) {
            "replied_to" => add(RefKind::Reply, &known["id"]),
            "quoted" => add(RefKind::Quote, &known["id"]),
            "retweeted" => add(RefKind::Repost, &known["id"]),
            _ => {}
        }
    }

    let replying = &item["replying_to"];
    let reply = [
        &item["replying_to_status"],
        &replying["status"],
        &item["in_reply_to_status_id_str"],
        &item["in_reply_to_status_id"],
    ];
    if let Some(reply) = reply.into_iter().find(|v| truthy(v)) {
        add(RefKind::Reply, if reply.is_object() { &reply["id"] } else { reply });
    } else if actor_name(replying).is_some() {
        add(RefKind::Reply, &Value::Null);
    }

    let quote = first(item, &["quote", "quoted_status", "quoted_tweet"]);
    let quote_id = first(item, &["quoted_status_id_str", "quoted_status_id"]);
    if quote.is_object() {
        add(RefKind::Quote, &quote["id"]);
    } else if truthy(quote_id) {
        add(RefKind::Quote, quote_id);
    }

    let repost = first(item, &["retweet", "retweeted_status", "retweeted_tweet"]);
    let flagged = *repost == true
        || item["is_retweet"] == true
        || truthy(&item["retweeted_status_id"])
        || reposter(item).is_some_and(Value::is_object);
    if repost.is_object() {
        add(RefKind::Repost, &repost["id"]);
    } else if flagged {
        add(RefKind::Repost, first(item, &["retweeted_status_id", "id"]));
    } else if !refs.iter().any(|(kind, _)| *kind == RefKind::Repost) && looks_like_retweet(body) {
        refs.push((RefKind::Repost, None));
    }
    refs
}

/// 旧式转帖正文以「RT @用户名: 」开头。
fn looks_like_retweet(body: &str) -> bool {
    body.strip_prefix("RT @")
        .and_then(|rest| rest.split_once(": "))
        .is_some_and(|(name, _)| valid_username(name))
}

fn article(value: &Value) -> Article {
    let blocks = || {
        let lines: Vec<_> = array(&value["content"]["blocks"]).iter().map(|b| clean(&b["text"])).collect();
        lines.join("\n").trim().to_owned()
    };
    let body = [clean(&value["plain_text"]), clean(&value["text"]), clean(&value["content"]), blocks()];
    let body = body.into_iter().chain([clean(&value["preview_text"])]).find(|t| !t.trim().is_empty());
    Article { title: clean(&value["title"]), body: body.unwrap_or_default() }
}

fn poll(value: &Value) -> Poll {
    let options = array(first(value, &["choices", "options"])).iter().take(8).filter_map(|choice| {
        let label = clean(&choice["label"]).trim().to_owned();
        let votes = choice["count"].as_u64().or(choice["votes"].as_u64());
        (!label.is_empty()).then_some((label, votes))
    });
    let ends_at = stamp(first(value, &["ends_at", "end_datetime"]));
    let closed = match text(&value["voting_status"]) {
        "open" => Some(false),
        "closed" => Some(true),
        _ => ends_at.map(|end| end <= clock::now()),
    };
    Poll { options: options.collect(), ends_at, closed }
}

fn card(post: &Value) -> Option<Card> {
    let value = if post["card"].is_object() {
        &post["card"]
    } else {
        first(&post["media"], &["broadcast", "external"])
    };
    if !value.is_object() {
        return None;
    }
    let description = match text(&value["state"]) {
        "LIVE" => "直播中".to_owned(),
        "ENDED" => "直播已结束".to_owned(),
        _ => clean(&value["description"]),
    };
    let url = ["expanded_url", "url"].iter().find_map(|key| content::web_link(text(&value[key])));
    let card = Card { title: clean(&value["title"]), description, url };
    (card.url.is_some() || !card.title.is_empty() || !card.description.is_empty()).then_some(card)
}

fn links(post: &Value, body: &str, media: &[Media]) -> Vec<Link> {
    let known = content::short_links(body);
    let mut found: Vec<Link> = Vec::new();
    let mut add = |entry: &Value, facet: bool| {
        let short = [if facet { text(&entry["original"]) } else { "" }, text(&entry["url"])];
        let Some(short) = short.into_iter().find(|s| !s.is_empty()).filter(|s| known.contains(s)) else {
            return;
        };
        let at = found.iter().position(|link| link.short == short).unwrap_or_else(|| {
            found.push(Link { short: short.to_owned(), ..Default::default() });
            found.len() - 1
        });
        let link = &mut found[at];
        if facet && entry["type"] == "media" && !media.is_empty() {
            link.media_key = Some(media[0].key.clone());
        } else if let Some(item) = media.iter().find(|item| entry["media_key"] == item.key.as_str()) {
            link.media_key = Some(item.key.clone());
        }
        if let Some(url) = content::web_link(text(&entry[if facet { "replacement" } else { "expanded_url" }]))
        {
            link.expanded = Some(url);
        }
        for (slot, key) in [(&mut link.title, "title"), (&mut link.description, "description")] {
            let value = clean(&entry[key]);
            if !value.is_empty() {
                *slot = value;
            }
        }
    };
    for facet in array(&post["raw_text"]["facets"]) {
        if matches!(text(&facet["type"]), "url" | "media") {
            add(facet, true);
        }
    }
    for block in [post, &post["note_tweet"]] {
        array(&block["entities"]["urls"]).iter().for_each(|entry| add(entry, false));
    }
    found
}

// ---- 附件 ----

fn media(post: &Value, post_id: &str) -> (Vec<Media>, bool) {
    let block = &post["media"];
    let mut unsupported = ["audio", "voice", "broadcast"].iter().any(|key| truthy(&block[key]));
    // 第二项是所在栏目暗示的类型，条目自己写了就以条目为准。
    let mut entries: Vec<(&Value, &str)> = Vec::new();
    for (key, kind) in [("all", ""), ("photos", "photo"), ("videos", "video"), ("gifs", "gif")] {
        match &block[key] {
            Value::Array(items) => entries.extend(items.iter().map(|item| (item, kind))),
            other => unsupported |= truthy(other),
        }
    }
    entries.extend(array(block).iter().map(|item| (item, "")));
    let article_media: Vec<Value> = std::iter::once(&post["article"]["cover_media"])
        .chain(array(&post["article"]["media_entities"]))
        .filter(|entity| entity.is_object())
        .map(article_media)
        .collect();
    entries.extend(article_media.iter().map(|item| (item, "")));
    if post["card"]["image"].is_object() {
        entries.push((&post["card"]["image"], "photo"));
    }

    let mut result: Vec<Media> = Vec::new();
    let mut seen_urls = HashSet::new();
    let mut seen_ids = HashSet::new();
    for (index, (entry, hint)) in entries.into_iter().enumerate() {
        let direct = media_url(text(&entry["url"]));
        let mime = text(first(entry, &["content_type", "mime_type"]));
        let declared = text(&entry["type"]).trim().to_lowercase();
        let declared = if declared.is_empty() { hint } else { &declared };
        let kind = match declared {
            "" | "photo" | "image" => match &direct {
                Some(url) if is_gif_url(url) || is_gif_type(mime) => MediaKind::Gif,
                Some(url) if declared.is_empty() && url.path().contains("/tweet_video/") => MediaKind::Gif,
                Some(url) if declared.is_empty() && url.host_str() == Some("video.twimg.com") => {
                    MediaKind::Video
                }
                Some(_) => MediaKind::Photo,
                None if declared.is_empty() => {
                    unsupported = true;
                    continue;
                }
                None => MediaKind::Photo,
            },
            "gif" | "animated_gif" => MediaKind::Gif,
            "video" => MediaKind::Video,
            _ => {
                unsupported = true;
                continue;
            }
        };
        let url = match kind {
            MediaKind::Photo => direct.clone(),
            _ => playable(entry, direct.as_ref(), kind == MediaKind::Gif),
        }
        .map(String::from);
        let direct = direct.map(String::from);
        let id = number_id(&entry["id"]);
        let repeated = [&url, &direct].into_iter().flatten().any(|url| seen_urls.contains(url))
            || id.as_ref().is_some_and(|id| seen_ids.contains(id));
        if repeated {
            continue;
        }
        let Some(url) = url else {
            unsupported = true;
            continue;
        };
        seen_urls.insert(url.clone());
        seen_urls.extend(direct);
        seen_ids.extend(id.clone());
        let prefix = match kind {
            MediaKind::Photo => 3,
            MediaKind::Video => 7,
            MediaKind::Gif => 16,
        };
        let given = text(&entry["media_key"]);
        let valid = (1..=64).contains(&given.len())
            && given.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
        let mut key = match (valid, id) {
            (true, _) => given.to_owned(),
            (false, Some(id)) => format!("{prefix}_{id}"),
            (false, None) => format!("{prefix}_{post_id}_{index}"),
        };
        if result.iter().any(|item| item.key == key) {
            key = format!("{prefix}_{post_id}_x{index}");
        }
        let alt = clean(first(entry, &["alt_text", "altText", "alt"])).trim().to_owned();
        let size = |key: &str| entry[key].as_i64().filter(|v| (1..=i32::MAX as i64).contains(v));
        result.push(Media {
            key,
            kind,
            url,
            width: size("width"),
            height: size("height"),
            alt: (!alt.is_empty()).then(|| alt.chars().take(4096).collect()),
        });
        if result.len() >= MAX_MEDIA {
            break;
        }
    }
    (result, unsupported)
}

/// 长文章的附件包了一层，展开成普通附件的样子。
fn article_media(entity: &Value) -> Value {
    let info = &entity["media_info"];
    if !info.is_object() {
        return entity.clone();
    }
    let video = &info["video_info"];
    if video.is_object() {
        let kind = if truthy(&info["type"]) { info["type"].clone() } else { "video".into() };
        return serde_json::json!({
            "media_key": entity["media_key"], "id": entity["media_id"], "type": kind,
            "variants": video["variants"], "alt_text": info["ext_alt_text"],
        });
    }
    serde_json::json!({
        "media_key": entity["media_key"], "id": entity["media_id"], "type": "photo",
        "url": info["original_img_url"], "width": info["original_img_width"], "height": info["original_img_height"],
    })
}

/// 选码率最高的 MP4。原生 GIF 排在任何 MP4 之后，流媒体清单不能直接发送。
pub(super) fn playable(entry: &Value, direct: Option<&Url>, allow_gif: bool) -> Option<Url> {
    let rank = |url: &Url, item: &Value| -> Option<i64> {
        let mime = text(first(item, &["content_type", "mime_type"])).to_lowercase();
        let container = text(&item["container"]).to_lowercase();
        let path = url.path().to_lowercase();
        if path.contains(".m3u8") || mime.contains("mpegurl") || container == "m3u8" {
            None
        } else if mime == "video/mp4" || container == "mp4" || path.ends_with(".mp4") {
            Some(first(item, &["bitrate", "bit_rate"]).as_i64().unwrap_or(0).max(0))
        } else if allow_gif && (is_gif_type(&mime) || container == "gif" || is_gif_url(url)) {
            Some(-1)
        } else {
            None
        }
    };
    let variants = ["formats", "variants"].iter().flat_map(|key| array(&entry[key])).filter_map(|item| {
        let url = media_url(text(&item["url"]))?;
        Some((rank(&url, item)?, url))
    });
    let direct = direct.and_then(|url| Some((rank(url, entry)?.min(0), url.clone())));
    // 同码率时保留先出现的。
    variants.chain(direct).reduce(|best, next| if next.0 > best.0 { next } else { best }).map(|(_, url)| url)
}

/// 附件只允许来自 X 自己的两个媒体域名，头像和表情图不算附件。
pub fn media_url(value: &str) -> Option<Url> {
    if value.is_empty() || value.len() > 2048 || !value.bytes().all(|b| b.is_ascii_graphic()) {
        return None;
    }
    let value = value.replace("&amp;", "&");
    let mut url = Url::parse(&match value.strip_prefix("http://") {
        Some(rest) => format!("https://{rest}"),
        None => value,
    })
    .ok()?;
    let allowed = url.scheme() == "https"
        && matches!(url.host_str(), Some("pbs.twimg.com" | "video.twimg.com"))
        && url.port().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && url.fragment().is_none()
        && url.path().len() > 1
        && !["/profile_images/", "/profile_banners/", "/emoji/"].iter().any(|p| url.path().starts_with(p));
    if !allowed {
        return None;
    }
    // Telegram 不收 WebP 照片，向 X 要 JPG 版本。
    if url.query_pairs().any(|(k, v)| k.eq_ignore_ascii_case("format") && v.eq_ignore_ascii_case("webp")) {
        let pairs: Vec<(String, String)> = url
            .query_pairs()
            .map(|(k, v)| {
                let webp = k.eq_ignore_ascii_case("format") && v.eq_ignore_ascii_case("webp");
                (k.into_owned(), if webp { "jpg".into() } else { v.into_owned() })
            })
            .collect();
        url.query_pairs_mut().clear().extend_pairs(pairs);
    }
    Some(url)
}

fn is_gif_type(mime: &str) -> bool {
    matches!(mime.split(';').next().unwrap_or_default().trim().to_lowercase().as_str(), "image/gif" | "gif")
}

fn is_gif_url(url: &Url) -> bool {
    url.path().to_lowercase().ends_with(".gif")
        || (url.host_str() == Some("pbs.twimg.com")
            && url
                .query_pairs()
                .any(|(k, v)| k.eq_ignore_ascii_case("format") && v.eq_ignore_ascii_case("gif")))
}

fn actor_name(actor: &Value) -> Option<String> {
    let name = if actor.is_object() { first(actor, &["screen_name", "username"]) } else { actor };
    Some(text(name).trim()).filter(|name| valid_username(name)).map(str::to_owned)
}

fn created_at(item: &Value) -> Option<Stamp> {
    stamp(&item["created_timestamp"]).or_else(|| stamp(&item["created_at"]))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn query() -> Query {
        Query { user_id: "7".into(), username: "nasa".into(), since_id: None, start: None, cursor: None }
    }

    fn item(id: u64) -> Value {
        json!({"id": id.to_string(), "text": format!("帖子 {id}"), "created_timestamp": 1_766_000_000 + id,
               "author": {"id": "7", "screen_name": "NASA"}})
    }

    #[test]
    fn 读到上次位置就停并跳过他人内容() {
        let mut other = item(12);
        other["author"] = json!({"id": "8", "screen_name": "other"});
        let mut pinned = item(3);
        pinned["pinned"] = true.into();
        let rows =
            json!({"statuses": [pinned, item(11), other, item(10), item(9)], "cursor": {"bottom": "next"}});
        let page = parse_timeline(&rows, &Query { since_id: Some("9".into()), ..query() }).unwrap();
        assert_eq!(page.posts.iter().map(|p| p.id.as_str()).collect::<Vec<_>>(), ["11", "10"]);
        assert_eq!(page.next, None);

        let page = parse_timeline(&rows, &Query { since_id: Some("4".into()), ..query() }).unwrap();
        assert_eq!(page.next.as_deref(), Some("next"));
    }

    #[test]
    fn 只有原帖号的转帖保留标记() {
        let mut row = item(5);
        row["author"] = json!({"id": "8", "screen_name": "other"});
        row["reposted_by"] = json!({"id": "7", "screen_name": "nasa"});
        let page =
            parse_timeline(&json!({"statuses": [row]}), &Query { since_id: Some("9".into()), ..query() })
                .unwrap();
        let post = &page.posts[0];
        assert!(post.uses_original_id);
        assert_eq!(post.original_id(), Some("5"));
        assert_eq!(post.reposted_from.as_deref(), Some("other"));
    }

    #[test]
    fn 补齐空帖也要核实作者和转帖身份() {
        let mut empty = item(11);
        empty["text"] = "".into();
        let mut other = item(11);
        other["author"]["id"] = "8".into();
        let mut repost = item(11);
        repost["author"] = json!({"id": "8", "screen_name": "other"});
        repost["reposted_by"] = json!({"id": "7", "screen_name": "nasa"});
        let rows = json!({"statuses": [empty, other, repost]});
        let page = parse_timeline(&rows, &query()).unwrap();
        assert_eq!(page.posts.len(), 1);
        assert!(page.posts[0].text.is_empty() && !page.posts[0].has(RefKind::Repost));
    }

    #[test]
    fn 空壳缺少回复信息时由完整帖确定类型() {
        let mut empty = item(11);
        empty["text"] = "".into();
        let mut reply = item(11);
        reply["in_reply_to_status_id"] = "9".into();
        let rows = json!({"statuses": [empty, reply]});
        let page = parse_timeline(&rows, &query()).unwrap();
        assert_eq!(page.posts.len(), 1);
        assert!(page.posts[0].has(RefKind::Reply) && page.posts[0].text == "帖子 11");
    }

    #[test]
    fn 同页重复帖无论顺序均保留受限标记() {
        let mut restricted = item(11);
        restricted["text"] = "".into();
        restricted["possibly_sensitive"] = true.into();
        for rows in [[restricted.clone(), item(11)], [item(11), restricted]] {
            let page = parse_timeline(&json!({"statuses": rows}), &query()).unwrap();
            assert_eq!(page.posts.len(), 1);
            let content = content::normalize(&page.posts[0]);
            assert!(content.restricted && !content.text.contains("帖子 11"));
        }
    }

    #[test]
    fn 附件选最高码率并拒绝外站地址() {
        let mut row = item(5);
        row["media"] = json!({"all": [
            {"type": "video", "url": "https://video.twimg.com/a.m3u8", "id": "1", "formats": [
                {"url": "https://video.twimg.com/low.mp4", "bitrate": 100, "container": "mp4"},
                {"url": "https://video.twimg.com/high.mp4", "bitrate": 900, "container": "mp4"}]},
            {"type": "photo", "url": "https://pbs.twimg.com/media/A?format=webp&name=large", "id": "2"},
            {"type": "photo", "url": "https://evil.example/x.jpg", "id": "3"}],
            "photos": [{"url": "https://pbs.twimg.com/media/A?format=webp&name=large", "id": "2"}]});
        let post = convert(&row, "5", 0);
        let urls: Vec<_> = post.media.iter().map(|m| m.url.as_str()).collect();
        assert_eq!(
            urls,
            ["https://video.twimg.com/high.mp4", "https://pbs.twimg.com/media/A?format=jpg&name=large"]
        );
        assert!(post.unsupported);
    }

    #[test]
    fn 半个表情不会拖垮整页() {
        let raw = br#"{"statuses": [], "a": "x\ud83d", "b": "\ud83d\ude00", "c": "\\ud83d"}"#;
        let value = parse_payload(raw).unwrap();
        assert_eq!(value["a"], "x\u{fffd}");
        assert_eq!(value["b"], "😀");
        assert_eq!(value["c"], "\\ud83d");
    }

    #[test]
    fn 错误代码分类() {
        let parse = |value: Value| parse_payload(value.to_string().as_bytes()).unwrap_err();
        assert_eq!(parse(json!({"code": 404})), SourceError::NotFound);
        assert_eq!(parse(json!({"code": 404, "reason": "suspended"})), SourceError::Denied);
        assert_eq!(parse(json!({"code": 429})), SourceError::RateLimited(None));
        assert_eq!(parse_payload(b"[]").unwrap_err(), SourceError::Invalid);
    }

    #[test]
    fn 敏感附件让整条受限() {
        let mut row = item(5);
        row["media"] =
            json!({"photos": [{"url": "https://pbs.twimg.com/media/A.jpg", "possibly_sensitive": true}]});
        assert!(convert(&row, "5", 0).restricted);
    }
}
