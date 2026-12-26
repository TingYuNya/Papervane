//! 入库：认出是不是同一条帖子，补全内容，再给每条符合的规则排一个投递任务。
//!
//! 同一帖子在同一频道只会有一个任务，由数据表的唯一约束保证，重复采集不会重复发送。

use std::collections::HashSet;

use anyhow::Result;
use rusqlite::{Connection, params};
use sha2::{Digest, Sha256};
use url::Url;

use crate::{
    clock,
    source::{Media, RawPost, RefKind, content::Content, content::MAX_MEDIA, id_number},
    store::{Filters, StoredMedia, StoredPost, exists, list, new_id},
};

pub struct Origin<'a> {
    pub source_id: &'a str,
    /// X 账号的数字编号。
    pub author_id: &'a str,
    /// 只为这些关注关系创建任务。
    pub links: &'a HashSet<String>,
    /// 超出线路名额、暂不接收新帖的规则。
    pub limited: &'a [String],
}

/// 只知道原帖号的转帖，用「来源摘要:原帖号」作编号，避免和原帖混为一条。
fn repost_key(source_id: &str, original_id: &str) -> Option<String> {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    if original_id.len() > 20 {
        return None;
    }
    let digest = Sha256::digest(source_id);
    let bits = u64::from_be_bytes(digest[..8].try_into().ok()?);
    let prefix: String = (0..10).map(|i| ALPHABET[(bits >> (58 - 6 * i)) as usize & 63] as char).collect();
    Some(format!("r{prefix}:{original_id}"))
}

/// 返回新建的任务数。身份有冲突的帖子不入库，返回空。
pub fn persist(db: &Connection, origin: &Origin, raw: &RawPost, content: &Content) -> Result<Option<usize>> {
    let Some(created_at) = raw.created_at else { return Ok(None) };
    let capture = needs_capture(raw, content);
    if id_number(&raw.id).is_none() || (content.text.is_empty() && content.media.is_empty() && !capture) {
        return Ok(None);
    }
    let original_id = raw.original_id();
    let is_repost = raw.has(RefKind::Repost);
    let stored_id = if raw.uses_original_id {
        let Some(key) = repost_key(origin.source_id, &raw.id) else { return Ok(None) };
        key
    } else {
        raw.id.clone()
    };

    let existing = match find_existing(db, origin.source_id, raw, &stored_id, original_id, is_repost)? {
        Lookup::Conflict => return Ok(None),
        Lookup::Missing => None,
        Lookup::Found(post) => Some(*post),
    };
    let mut post = match existing {
        Some(mut post) => {
            let same = post.source_id == origin.source_id
                && (post.author_id == origin.author_id || post.author_id.starts_with("rss:"))
                && (post.is_repost == is_repost || content.restricted)
                && (original_id.is_none()
                    || post.original_id.is_none()
                    || post.original_id.as_deref() == original_id);
            if !same {
                return Ok(None);
            }
            if let Some(original) = original_id {
                post.original_id = Some(original.to_owned());
                if !raw.uses_original_id
                    && Some(&post.x_post_id) == repost_key(origin.source_id, original).as_ref()
                {
                    // 现在知道转帖自己的编号了，只换对外编号，已有任务不受影响。
                    post.x_post_id = raw.id.clone();
                    post.x_created_at = created_at;
                }
            }
            post
        }
        None => StoredPost {
            id: new_id(),
            x_post_id: stored_id,
            source_id: origin.source_id.to_owned(),
            author_id: origin.author_id.to_owned(),
            conversation_id: raw.conversation_id.clone(),
            original_id: original_id.map(str::to_owned),
            restricted: false,
            verified: true,
            text: String::new(),
            short_urls: Vec::new(),
            x_created_at: created_at,
            is_reply: false,
            is_quote: false,
            is_repost,
            media: Vec::new(),
        },
    };
    enrich(&mut post, raw, content);
    save(db, &post, capture)?;
    Ok(Some(create_tasks(db, origin, &post)?))
}

enum Lookup {
    Missing,
    Conflict,
    Found(Box<StoredPost>),
}

fn find_existing(
    db: &Connection,
    source_id: &str,
    raw: &RawPost,
    stored_id: &str,
    original_id: Option<&str>,
    is_repost: bool,
) -> Result<Lookup> {
    let found = |post: Option<StoredPost>| post.map_or(Lookup::Missing, |post| Lookup::Found(post.into()));
    let direct = StoredPost::by_x_id(db, &raw.id)?;
    // 旧版曾把转帖存在原帖号下。只挪开编号，历史任务和内容不动。
    if let Some(old) = direct.as_ref().filter(|post| post.is_repost && post.original_id.is_none()) {
        let same_source = old.source_id == source_id;
        if (raw.uses_original_id && same_source) || (!is_repost && !same_source) {
            let Some(key) = repost_key(&old.source_id, &raw.id) else { return Ok(Lookup::Conflict) };
            if StoredPost::by_x_id(db, &key)?.is_some() {
                return Ok(Lookup::Conflict);
            }
            db.execute(
                "UPDATE x_posts SET x_post_id = ?2, repost_original_id = ?3 WHERE id = ?1",
                params![old.id, key, raw.id],
            )?;
            return if raw.uses_original_id {
                Ok(found(StoredPost::by_x_id(db, &key)?))
            } else {
                Ok(Lookup::Missing)
            };
        }
    }
    let existing = if raw.uses_original_id { StoredPost::by_x_id(db, stored_id)? } else { direct };
    let (None, Some(original)) = (&existing, original_id) else { return Ok(found(existing)) };
    if raw.uses_original_id {
        // 公开时间线分不出同一原帖的多次转发，归到最近一次。
        return Ok(found(StoredPost::latest_repost(db, source_id, original)?));
    }
    match repost_key(source_id, original) {
        Some(key) => Ok(found(StoredPost::by_x_id(db, &key)?)),
        None => Ok(Lookup::Missing),
    }
}

/// 合并内容。正文只会变得更完整，受限标记一旦打上不可撤销。
fn enrich(post: &mut StoredPost, raw: &RawPost, content: &Content) {
    if content.restricted {
        post.restricted = true;
        post.text = content.text.clone();
    }
    if post.restricted {
        if !post.verified {
            post.text =
                format!("内容可能敏感或受限，请在 X 查看 {}", crate::source::content::post_link(&raw.id));
        }
        post.verified = true;
        post.short_urls.clear();
        post.media.clear();
        return;
    }
    if !post.verified {
        // 旧版遗留、来源说不清的内容整份换掉，不参与合并。
        post.text.clear();
        post.short_urls.clear();
        post.media.clear();
        (post.is_reply, post.is_quote) = (false, false);
        post.verified = true;
    }
    let old = post.text.trim();
    let longer = content.text.trim().chars().count() > old.chars().count();
    let continues =
        old.is_empty() || content.expanded || content.text.contains(old.trim_end_matches(['…', '.']));
    if longer && continues {
        post.text = content.text.clone();
        post.short_urls = content.short_urls.clone();
    } else if post.text == content.text {
        for url in &content.short_urls {
            if !post.short_urls.contains(url) {
                post.short_urls.push(url.clone());
            }
        }
    }
    post.is_reply |= raw.has(RefKind::Reply);
    post.is_quote |= raw.has(RefKind::Quote);
    if post.conversation_id.is_none() {
        post.conversation_id = raw.conversation_id.clone();
    }
    content.media.iter().for_each(|item| merge_media(post, item));
}

/// 同一附件可能换了编号或尺寸参数，按编号或「域名加路径」认定。
fn merge_media(post: &mut StoredPost, item: &Media) {
    let identity = |url: &str| {
        Url::parse(url).ok().map(|url| (url.host_str().map(str::to_owned), url.path().to_owned()))
    };
    let same_file =
        |url: &Option<String>| url.as_deref().is_some_and(|url| identity(url) == identity(&item.url));
    let known = post.media.iter_mut().find(|row| row.key == item.key || same_file(&row.url));
    if let Some(row) = known {
        let compatible = row.kind == item.kind.stored() && (row.url.is_none() || same_file(&row.url));
        if compatible {
            row.url.get_or_insert_with(|| item.url.clone());
            row.width = row.width.or(item.width);
            row.height = row.height.or(item.height);
            row.alt = row.alt.take().or_else(|| item.alt.clone());
        }
    } else if post.media.len() < MAX_MEDIA {
        let position = post.media.iter().map(|row| row.position + 1).max().unwrap_or(0);
        post.media.push(StoredMedia {
            id: new_id(),
            key: item.key.clone(),
            kind: item.kind.stored().to_owned(),
            url: Some(item.url.clone()),
            width: item.width,
            height: item.height,
            alt: item.alt.clone(),
            position,
        });
    }
}

/// 只信任来源的结构化字段，不能由帖子正文中的一句话打开浏览器。
fn needs_capture(raw: &RawPost, content: &Content) -> bool {
    !content.restricted
        && !raw.restricted
        && !raw.has(RefKind::Repost)
        && content.media.is_empty()
        && (raw.unsupported
            || raw.poll.as_ref().is_some_and(|poll| poll.options.is_empty())
            || raw.article.as_ref().is_some_and(|article| article.body.trim().is_empty())
            || raw.card.as_ref().is_some_and(|card| {
                card.title.is_empty() && card.description.is_empty() && card.url.is_none()
            }))
}

fn save(db: &Connection, post: &StoredPost, capture: bool) -> Result<()> {
    let now = clock::now_text();
    db.execute(
        "INSERT INTO x_posts (id, x_post_id, x_source_id, author_x_user_id, conversation_id, repost_original_id,
            content_restricted, content_verified, text, media_short_urls, x_created_at, is_reply, is_quote,
            is_repost, created_at, capture_required)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16)
         ON CONFLICT (id) DO UPDATE SET x_post_id = excluded.x_post_id, conversation_id = excluded.conversation_id,
            repost_original_id = excluded.repost_original_id, content_restricted = excluded.content_restricted,
            content_verified = excluded.content_verified, text = excluded.text,
            media_short_urls = excluded.media_short_urls, x_created_at = excluded.x_created_at,
            is_reply = excluded.is_reply, is_quote = excluded.is_quote, capture_required = excluded.capture_required",
        params![
            post.id,
            post.x_post_id,
            post.source_id,
            post.author_id,
            post.conversation_id,
            post.original_id,
            post.restricted,
            post.verified,
            post.text,
            serde_json::to_string(&post.short_urls)?,
            clock::text(post.x_created_at),
            post.is_reply,
            post.is_quote,
            post.is_repost,
            now,
            capture && !post.restricted && post.media.is_empty(),
        ],
    )?;
    let keep: Vec<&str> = post.media.iter().map(|row| row.id.as_str()).collect();
    db.execute(
        "DELETE FROM x_post_media WHERE post_id = ?1 AND id NOT IN (SELECT value FROM json_each(?2))",
        params![post.id, serde_json::to_string(&keep)?],
    )?;
    for row in &post.media {
        db.execute(
            "INSERT INTO x_post_media (id, post_id, media_key, media_type, url, width, height, alt_text, position,
                created_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)
             ON CONFLICT (id) DO UPDATE SET url = excluded.url, width = excluded.width, height = excluded.height,
                alt_text = excluded.alt_text",
            params![
                row.id, post.id, row.key, row.kind, row.url, row.width, row.height, row.alt, row.position, now
            ],
        )?;
    }
    Ok(())
}

struct Target {
    rule_id: String,
    workspace_id: String,
    channel_id: String,
    link_id: String,
    filters: Filters,
    layout: String,
}

fn create_tasks(db: &Connection, origin: &Origin, post: &StoredPost) -> Result<usize> {
    // 只补规则启用之后的帖子，新建规则不会把历史内容倒进频道。
    let sql = "SELECT r.id, r.workspace_id, r.channel_id, l.id, r.include_originals, r.include_quotes,
            r.include_replies, r.include_reposts, r.require_image, r.require_video, r.include_images,
            coalesce(c.template_layout, w.template_layout)
         FROM subscriptions r JOIN telegram_channels c ON c.id = r.channel_id AND c.workspace_id = r.workspace_id
         JOIN workspaces w ON w.id = r.workspace_id
         JOIN workspace_x_sources l ON l.workspace_id = r.workspace_id AND l.x_source_id = r.x_source_id
         WHERE r.x_source_id = ?1 AND r.status = 'active' AND l.status = 'enabled'
         AND c.status = 'active' AND c.bot_can_post
         AND ?2 >= max(l.created_at, coalesce(r.activated_at, r.updated_at)) ORDER BY r.channel_id";
    // X 的时间只精确到秒，启用时刻向下取整到秒再比，避免漏掉同一秒的帖子。
    let created = clock::text(post.x_created_at + chrono::Duration::microseconds(999_999));
    let targets = list(db, sql, params![post.source_id, created], |row| {
        Ok(Target {
            rule_id: row.get(0)?,
            workspace_id: row.get(1)?,
            channel_id: row.get(2)?,
            link_id: row.get(3)?,
            filters: Filters {
                originals: row.get(4)?,
                quotes: row.get(5)?,
                replies: row.get(6)?,
                reposts: row.get(7)?,
                require_image: row.get(8)?,
                require_video: row.get(9)?,
                attach_media: row.get(10)?,
            },
            layout: row.get(11)?,
        })
    })?;
    let mut created = 0;
    for target in targets {
        let sendable = !post.text.is_empty()
            || (target.filters.attach_media
                && (!post.media.is_empty()
                    || exists(db, "SELECT 1 FROM x_posts WHERE id = ?1 AND capture_required", [&post.id])?));
        let wanted = origin.links.contains(&target.link_id)
            && !origin.limited.contains(&target.rule_id)
            && sendable
            && target.filters.matches(post)
            && crate::preferences::load(db, &target.rule_id)?.matches(&post.text);
        let sql = "SELECT 1 FROM delivery_tasks WHERE post_id = ?1 AND channel_id = ?2";
        if !wanted || exists(db, sql, [&post.id, &target.channel_id])? {
            continue;
        }
        db.execute(
            "INSERT INTO delivery_tasks (id, workspace_id, subscription_id, channel_id, post_id, template_layout,
                include_images, status, content_verified, enqueued_at, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 'queued', 1, ?8, ?8, ?8)",
            params![
                new_id(),
                target.workspace_id,
                target.rule_id,
                target.channel_id,
                post.id,
                target.layout,
                target.filters.attach_media,
                clock::now_text(),
            ],
        )?;
        created += 1;
    }
    Ok(created)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 转帖编号与旧版算法一致() {
        // 期望值由旧版 Python 的 repost_key 算出，搬家后能认出同一条转帖。
        assert_eq!(repost_key("source-1", "123").unwrap(), EXPECTED);
        assert_eq!(repost_key("source-1", &"1".repeat(21)), None);
    }

    const EXPECTED: &str = "r_6anRNeNKD:123";
}
