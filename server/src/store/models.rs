//! 各模块共用的数据结构，以及从数据行取值的方法。

use anyhow::Result;
use rusqlite::{Connection, Row, params};

use super::{find, list};
use crate::clock::{self, Stamp};

/// 空间角色。平台管理员在任何空间都视同所有者。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Role {
    Owner,
    Admin,
    Operator,
    Viewer,
}

impl Role {
    pub fn parse(value: &str) -> Self {
        match value {
            "owner" => Self::Owner,
            "admin" => Self::Admin,
            "operator" => Self::Operator,
            // 不认识的角色按最低权限处理。
            _ => Self::Viewer,
        }
    }

    pub fn manages(self) -> bool {
        matches!(self, Self::Owner | Self::Admin)
    }

    pub fn operates(self) -> bool {
        self.manages() || self == Self::Operator
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Owner => "所有者",
            Self::Admin => "管理员",
            Self::Operator => "操作员",
            Self::Viewer => "只读",
        }
    }
}

/// 一条规则要转发哪些内容。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Filters {
    pub originals: bool,
    pub quotes: bool,
    pub replies: bool,
    pub reposts: bool,
    pub require_image: bool,
    pub require_video: bool,
    /// 发送时是否附带图片和视频，不影响筛选。
    pub attach_media: bool,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Rule {
    pub id: String,
    pub workspace_id: String,
    pub channel_id: String,
    pub source_id: String,
    pub active: bool,
    pub filters: Filters,
    pub channel_title: String,
    pub username: String,
    /// 每次修改都会变。用来发现「你看的那一页已经过时」。
    pub updated_at: String,
}

impl Rule {
    const SELECT: &'static str = "SELECT r.id, r.workspace_id, r.channel_id, r.x_source_id, r.status,
        r.include_originals, r.include_quotes, r.include_replies, r.include_reposts,
        r.require_image, r.require_video, r.include_images, c.title, s.username, r.updated_at
        FROM subscriptions r JOIN telegram_channels c ON c.id = r.channel_id AND c.workspace_id = r.workspace_id
        JOIN x_sources s ON s.id = r.x_source_id";

    fn map(row: &Row) -> rusqlite::Result<Self> {
        Ok(Self {
            id: row.get(0)?,
            workspace_id: row.get(1)?,
            channel_id: row.get(2)?,
            source_id: row.get(3)?,
            active: row.get::<_, String>(4)? == "active",
            filters: Filters {
                originals: row.get(5)?,
                quotes: row.get(6)?,
                replies: row.get(7)?,
                reposts: row.get(8)?,
                require_image: row.get(9)?,
                require_video: row.get(10)?,
                attach_media: row.get(11)?,
            },
            channel_title: row.get(12)?,
            username: row.get(13)?,
            updated_at: row.get(14)?,
        })
    }

    pub fn get(db: &Connection, workspace: &str, id: &str) -> Result<Option<Self>> {
        let sql = format!("{} WHERE r.workspace_id = ?1 AND r.id = ?2", Self::SELECT);
        find(db, &sql, [workspace, id], Self::map)
    }

    pub fn all(db: &Connection, workspace: &str) -> Result<Vec<Self>> {
        let sql = format!("{} WHERE r.workspace_id = ?1 ORDER BY r.created_at, r.id", Self::SELECT);
        list(db, &sql, [workspace], Self::map)
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Channel {
    pub id: String,
    pub chat_id: i64,
    pub title: String,
    pub username: Option<String>,
    pub status: String,
    pub can_post: bool,
    pub updated_at: String,
}

impl Channel {
    const SELECT: &'static str =
        "SELECT id, telegram_chat_id, title, username, status, bot_can_post, updated_at
        FROM telegram_channels WHERE workspace_id = ?1";

    fn map(row: &Row) -> rusqlite::Result<Self> {
        Ok(Self {
            id: row.get(0)?,
            chat_id: row.get(1)?,
            title: row.get(2)?,
            username: row.get(3)?,
            status: row.get(4)?,
            can_post: row.get(5)?,
            updated_at: row.get(6)?,
        })
    }

    pub fn get(db: &Connection, workspace: &str, id: &str) -> Result<Option<Self>> {
        find(db, &format!("{} AND id = ?2", Self::SELECT), [workspace, id], Self::map)
    }

    pub fn all(db: &Connection, workspace: &str) -> Result<Vec<Self>> {
        list(db, &format!("{} ORDER BY created_at, id", Self::SELECT), [workspace], Self::map)
    }

    pub fn ready(&self) -> bool {
        self.status == "active" && self.can_post
    }
}

/// 某个空间关注的 X 账号。账号资料全局共用，启停状态各空间独立。
#[derive(Clone, Debug, PartialEq)]
pub struct Followed {
    pub id: String,
    pub username: String,
    pub display_name: String,
    /// 账号本身的状态：`active`、`pending_verification`、`invalid`、`disabled`。
    pub status: String,
    pub enabled: bool,
    pub issue: Option<String>,
    pub updated_at: String,
}

impl Followed {
    const SELECT: &'static str = "SELECT s.id, s.username, s.display_name, s.status, l.status,
        l.collection_issue, l.updated_at FROM workspace_x_sources l
        JOIN x_sources s ON s.id = l.x_source_id WHERE l.workspace_id = ?1";

    fn map(row: &Row) -> rusqlite::Result<Self> {
        Ok(Self {
            id: row.get(0)?,
            username: row.get(1)?,
            display_name: row.get(2)?,
            status: row.get(3)?,
            enabled: row.get::<_, String>(4)? == "enabled",
            issue: row.get(5)?,
            updated_at: row.get(6)?,
        })
    }

    pub fn get(db: &Connection, workspace: &str, id: &str) -> Result<Option<Self>> {
        find(db, &format!("{} AND s.id = ?2", Self::SELECT), [workspace, id], Self::map)
    }

    pub fn by_name(db: &Connection, workspace: &str, username: &str) -> Result<Option<Self>> {
        find(db, &format!("{} AND s.username = ?2", Self::SELECT), [workspace, username], Self::map)
    }

    pub fn all(db: &Connection, workspace: &str) -> Result<Vec<Self>> {
        list(db, &format!("{} ORDER BY l.created_at, s.id", Self::SELECT), [workspace], Self::map)
    }

    pub fn ready(&self) -> bool {
        self.status == "active" && self.enabled
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoredMedia {
    pub id: String,
    pub key: String,
    /// `photo`、`video` 或 `animated_gif`。
    pub kind: String,
    pub url: Option<String>,
    pub width: Option<i64>,
    pub height: Option<i64>,
    pub alt: Option<String>,
    pub position: i64,
}

#[derive(Clone, Debug)]
pub struct StoredPost {
    pub id: String,
    /// 通常就是 X 帖号。转帖只知道原帖号时，存「来源摘要:原帖号」。
    pub x_post_id: String,
    pub source_id: String,
    pub author_id: String,
    pub conversation_id: Option<String>,
    pub original_id: Option<String>,
    pub restricted: bool,
    pub verified: bool,
    pub text: String,
    pub short_urls: Vec<String>,
    pub x_created_at: Stamp,
    pub is_reply: bool,
    pub is_quote: bool,
    pub is_repost: bool,
    pub media: Vec<StoredMedia>,
}

impl StoredPost {
    pub fn get(db: &Connection, id: &str) -> Result<Option<Self>> {
        Self::one(db, "id = ?1", params![id])
    }

    pub fn by_x_id(db: &Connection, x_post_id: &str) -> Result<Option<Self>> {
        Self::one(db, "x_post_id = ?1", params![x_post_id])
    }

    pub fn latest_repost(db: &Connection, source_id: &str, original_id: &str) -> Result<Option<Self>> {
        let filter = "x_source_id = ?1 AND is_repost AND repost_original_id = ?2
                      ORDER BY x_created_at DESC, id DESC LIMIT 1";
        Self::one(db, filter, params![source_id, original_id])
    }

    fn one(db: &Connection, filter: &str, args: impl rusqlite::Params) -> Result<Option<Self>> {
        let sql = format!(
            "SELECT id, x_post_id, x_source_id, author_x_user_id, conversation_id, repost_original_id,
             content_restricted, content_verified, text, media_short_urls, x_created_at,
             is_reply, is_quote, is_repost FROM x_posts WHERE {filter}"
        );
        let post = find(db, &sql, args, |row| {
            Ok(Self {
                id: row.get(0)?,
                x_post_id: row.get(1)?,
                source_id: row.get(2)?,
                author_id: row.get(3)?,
                conversation_id: row.get(4)?,
                original_id: row.get(5)?,
                restricted: row.get(6)?,
                verified: row.get(7)?,
                text: row.get(8)?,
                short_urls: json(row.get(9)?),
                x_created_at: stamp(row, 10)?,
                is_reply: row.get(11)?,
                is_quote: row.get(12)?,
                is_repost: row.get(13)?,
                media: Vec::new(),
            })
        })?;
        let Some(mut post) = post else { return Ok(None) };
        let sql = "SELECT id, media_key, media_type, url, width, height, alt_text, position
                   FROM x_post_media WHERE post_id = ?1 ORDER BY position, id";
        post.media = list(db, sql, [&post.id], |row| {
            Ok(StoredMedia {
                id: row.get(0)?,
                key: row.get(1)?,
                kind: row.get(2)?,
                url: row.get(3)?,
                width: row.get(4)?,
                height: row.get(5)?,
                alt: row.get(6)?,
                position: row.get(7)?,
            })
        })?;
        Ok(Some(post))
    }
}

/// 读 JSON 文本列。空值或损坏时用默认值。
pub fn json<T: serde::de::DeserializeOwned + Default>(value: Option<String>) -> T {
    value.and_then(|raw| serde_json::from_str(&raw).ok()).unwrap_or_default()
}

pub fn stamp(row: &Row, index: usize) -> rusqlite::Result<Stamp> {
    optional_stamp(row, index)?.ok_or(rusqlite::Error::InvalidColumnType(
        index,
        "时间".into(),
        rusqlite::types::Type::Text,
    ))
}

pub fn optional_stamp(row: &Row, index: usize) -> rusqlite::Result<Option<Stamp>> {
    Ok(row.get::<_, Option<String>>(index)?.as_deref().and_then(clock::parse))
}
