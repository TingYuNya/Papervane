//! 一个投递任务的完整现状，以及「此刻能不能发」的统一判断。

use std::collections::HashSet;

use anyhow::Result;
use rusqlite::{Connection, types::ValueRef};
use serde_json::Value;

use super::trial::EVIDENCE;
use crate::{
    clock::Stamp,
    rules::OWNER,
    store::{Filters, StoredPost, find, optional_stamp, stamp},
};

#[derive(Clone, Debug)]
pub struct Task {
    pub id: String,
    pub workspace_id: String,
    pub channel_id: String,
    pub post_id: String,
    pub rule_id: Option<String>,
    pub owner_id: Option<String>,
    pub status: String,
    pub attempt: i64,
    pub attach_media: bool,
    pub text_first: bool,
    pub message_id: Option<i64>,
    pub sent: bool,
    pub receipts: Vec<Value>,
    /// 有无法识别的回执，不能据此认定未发送。
    pub invalid_receipts: bool,
    pub next_attempt_at: Option<Stamp>,
    pub error: Option<String>,
    /// 与 `updated_at` 都原样保留文本，用作「任务有没有被别人动过」的凭据。
    pub created_at: String,
    pub updated_at: String,
    pub reviewed_at: Option<String>,

    pub chat_id: i64,
    pub channel_title: String,
    pub channel_username: Option<String>,
    pub channel_status: String,
    pub channel_can_post: bool,
    pub channel_retry_at: Option<Stamp>,
    pub disconnected_at: Option<String>,

    pub rule_active: bool,
    pub filters: Option<Filters>,
    /// 规则、频道、来源仍属于同一空间，且来源仍在关注并启用。
    pub in_scope: bool,
    /// 内容来源已核实。旧版遗留的未核实内容不发送。
    pub content_visible: bool,
    trial_eligibility: Eligibility,

    pub source_username: String,
    pub source_name: String,
    pub post_x_id: String,
    pub post_created_at: Stamp,
}

/// 通过与否。不通过时给出代号，文字说明见 [`error_text`]。
pub type Eligibility = Result<(), &'static str>;

/// 旧库可能含有损坏或格式不符的回执。保留能核实的分段，异常内容不传给网页或日志。
fn read_receipts(value: ValueRef<'_>) -> (Vec<Value>, bool) {
    let mut parts = match value {
        ValueRef::Null => return (Vec::new(), false),
        ValueRef::Text(raw) => match serde_json::from_slice::<Option<Vec<Value>>>(raw) {
            Ok(Some(parts)) => parts,
            Ok(None) => return (Vec::new(), false),
            Err(_) => return (Vec::new(), true),
        },
        _ => return (Vec::new(), true),
    };
    let count = parts.len();
    let mut seen = HashSet::new();
    parts.retain_mut(|part| {
        let Some(ids) = part["message_ids"].as_array() else { return false };
        let Some(complete) = part["complete"].as_bool() else { return false };
        let expected = match (part["method"].as_str(), part["expected"].as_u64()) {
            (Some("sendMediaGroup"), Some(n @ 2..=10)) => n as usize,
            (Some("sendMessage" | "sendPhoto" | "sendVideo" | "sendAnimation"), Some(1)) => 1,
            _ => return false,
        };
        if ids.len() > 10 || (complete && ids.len() != expected) {
            return false;
        }
        for (index, id) in ids.iter().enumerate() {
            if !complete && id.is_null() {
                continue;
            }
            let Some(n) = id.as_i64().filter(|n| *n > 0) else { return false };
            if seen.contains(&n) || ids[..index].contains(id) {
                return false;
            }
        }
        seen.extend(ids.iter().filter_map(Value::as_i64));
        if let Some(fields) = part.as_object_mut() {
            fields
                .retain(|key, _| matches!(key.as_str(), "method" | "expected" | "message_ids" | "complete"));
        }
        true
    });
    let invalid = parts.len() != count;
    (parts, invalid)
}

impl Task {
    pub fn load(db: &Connection, id: &str) -> Result<Option<Self>> {
        Self::lookup(db, id, None)
    }

    /// 导入的旧任务可能错连到其他空间的频道。管理界面只展示两边都归当前空间的记录。
    /// 投递器仍需读到不一致的旧行，才能记录跳过原因并将其移出队列。
    pub(crate) fn for_workspace(db: &Connection, id: &str, space: &str) -> Result<Option<Self>> {
        Self::lookup(db, id, Some(space))
    }

    fn lookup(db: &Connection, id: &str, space: Option<&str>) -> Result<Option<Self>> {
        // 同帖可能有多次试发。已有发送痕迹（2）优先于尚未拿到回执的发送中（1）。
        let sql = format!(
            "SELECT t.id, t.workspace_id, t.channel_id, t.post_id, t.subscription_id, {OWNER}, t.status,
             t.attempt_count, t.include_images, t.template_layout = 'text_first', t.telegram_message_id,
             t.sent_at IS NOT NULL, t.receipt_parts, t.next_attempt_at, t.last_error_code,
             t.created_at, t.updated_at, t.reviewed_at,
             c.telegram_chat_id, c.title, c.username, c.status, c.bot_can_post, c.publish_retry_at, c.disconnected_at,
             coalesce(r.status = 'active', 0),
             r.include_originals, r.include_quotes, r.include_replies, r.include_reposts,
             r.require_image, r.require_video, r.include_images,
             c.workspace_id = t.workspace_id AND coalesce(r.workspace_id = t.workspace_id
                AND r.channel_id = t.channel_id AND r.x_source_id = p.x_source_id, 0)
                AND s.status = 'active' AND EXISTS (SELECT 1 FROM workspace_x_sources l
                WHERE l.workspace_id = t.workspace_id AND l.x_source_id = s.id AND l.status = 'enabled'),
             t.content_verified AND p.content_verified AND t.variant_id IS NULL,
             (SELECT max(CASE WHEN d.status IN ('uncertain', 'sent') OR {EVIDENCE} THEN 2
                              WHEN d.status = 'sending' THEN 1 END)
                FROM test_deliveries d JOIN delivery_tasks o ON o.id = d.source_delivery_id
                WHERE d.workspace_id = t.workspace_id AND d.channel_id = t.channel_id
                AND o.workspace_id = t.workspace_id AND o.post_id = t.post_id),
             s.username, s.display_name, p.x_post_id, p.x_created_at
             FROM delivery_tasks t JOIN telegram_channels c ON c.id = t.channel_id
             JOIN x_posts p ON p.id = t.post_id JOIN x_sources s ON s.id = p.x_source_id
             JOIN workspaces w ON w.id = t.workspace_id
             LEFT JOIN subscriptions r ON r.id = t.subscription_id WHERE t.id = ?1
             AND (?2 IS NULL OR (t.workspace_id = ?2 AND c.workspace_id = ?2))"
        );
        find(db, &sql, rusqlite::params![id, space], |row| {
            let rule_id: Option<String> = row.get(4)?;
            let (receipts, invalid_receipts) = read_receipts(row.get_ref(12)?);
            let filters = match rule_id {
                Some(_) => Some(Filters {
                    originals: row.get(26)?,
                    quotes: row.get(27)?,
                    replies: row.get(28)?,
                    reposts: row.get(29)?,
                    require_image: row.get(30)?,
                    require_video: row.get(31)?,
                    attach_media: row.get(32)?,
                }),
                None => None,
            };
            Ok(Self {
                id: row.get(0)?,
                workspace_id: row.get(1)?,
                channel_id: row.get(2)?,
                post_id: row.get(3)?,
                rule_id,
                owner_id: row.get(5)?,
                status: row.get(6)?,
                attempt: row.get(7)?,
                attach_media: row.get(8)?,
                text_first: row.get(9)?,
                message_id: row.get(10)?,
                sent: row.get(11)?,
                receipts,
                invalid_receipts,
                next_attempt_at: optional_stamp(row, 13)?,
                error: if invalid_receipts { Some("delivery_invalid_receipts".into()) } else { row.get(14)? },
                created_at: row.get(15)?,
                updated_at: row.get(16)?,
                reviewed_at: row.get(17)?,
                chat_id: row.get(18)?,
                channel_title: row.get(19)?,
                channel_username: row.get(20)?,
                channel_status: row.get(21)?,
                channel_can_post: row.get(22)?,
                channel_retry_at: optional_stamp(row, 23)?,
                disconnected_at: row.get(24)?,
                rule_active: row.get(25)?,
                filters,
                in_scope: row.get(33)?,
                content_visible: row.get(34)?,
                trial_eligibility: match row.get::<_, Option<u8>>(35)? {
                    None => Ok(()),
                    Some(1) => Err("delivery_trial_sending"),
                    Some(_) => Err("delivery_trial_pending"),
                },
                source_username: row.get(36)?,
                source_name: row.get(37)?,
                post_x_id: row.get(38)?,
                post_created_at: stamp(row, 39)?,
            })
        })
    }

    /// 频道里可能已经有这条消息的痕迹。有痕迹就不能自动重发。
    pub fn has_evidence(&self) -> bool {
        self.message_id.is_some() || self.sent || self.invalid_receipts || !self.receipts.is_empty()
    }

    pub fn eligibility(&self, post: &StoredPost) -> Eligibility {
        let checks = [
            (self.rule_active, "subscription_not_active"),
            (self.in_scope, "delivery_scope_mismatch"),
            (self.channel_status == "active" && self.channel_can_post, "channel_not_publishable"),
            (self.content_visible, "content_scope_unavailable"),
            (self.filters.is_some_and(|filters| filters.matches(post)), "delivery_rule_mismatch"),
        ];
        checks.into_iter().find(|(passed, _)| !passed).map_or(self.trial_eligibility, |(_, code)| Err(code))
    }

    /// 原帖链接。只知道原帖号的转帖没有自己的网址，用通用地址。
    pub fn post_url(&self) -> String {
        match self.post_x_id.split_once(':') {
            Some((_, original)) => crate::source::content::post_link(original),
            None => format!("https://x.com/{}/status/{}", self.source_username, self.post_x_id),
        }
    }

    pub fn message_url(&self) -> Option<String> {
        let message = self.message_id?;
        match &self.channel_username {
            Some(name) => Some(format!("https://t.me/{name}/{message}")),
            None => {
                let internal = self.chat_id.to_string().strip_prefix("-100")?.to_owned();
                Some(format!("https://t.me/c/{internal}/{message}"))
            }
        }
    }
}

/// 代号对应的中文说明。
pub fn error_text(code: &str) -> String {
    let (base, fallback) = code.strip_suffix("_fallback").map_or((code, false), |base| (base, true));
    let media = match base {
        "media_timeout" => "附件准备超时",
        "media_url_invalid" => "附件地址不在 X 的媒体域名内",
        "media_network_error" => "附件下载时网络异常",
        "media_type_invalid" => "附件格式不受支持",
        "media_cache_error" => "附件缓存暂时不可用",
        "media_size_invalid" => "附件为空或超过大小限制",
        "media_http_error" => "附件服务器拒绝请求或暂时不可用",
        "media_length_invalid" => "附件下载不完整",
        _ => "",
    };
    if !media.is_empty() {
        return if fallback { format!("{media}，已改发文字") } else { media.to_owned() };
    }
    match code {
        "forward_cooldown" => "普通用户每 5 分钟转发一帖，已按顺序排队",
        "telegram_429" => "Telegram 要求稍后再发，已排队等待",
        "telegram_unreachable" => "连不上 Telegram，消息没有发出，稍后自动重试",
        "media_partial_fallback" => "部分附件不可用，已发送其余内容",
        "telegram_media_fallback" => "Telegram 未接受附件，已改发文字",
        "capture_unavailable" => "暂时无法生成原帖截图",
        "capture_timeout" => "生成原帖截图超时",
        "capture_busy" => "截图服务正忙",
        "capture_login_required" => "原帖需要登录才能查看，已跳过截图",
        "capture_rejected" => "Telegram 拒收了截图",
        "capture_sent" => "截图已发送",
        "translation_unavailable" => "翻译服务未启用、无译文或超时，已发送原文",
        "legacy_content_unverified" | "content_scope_unavailable" => "旧内容的来源无法核实，未发送",
        "channel_disconnected" => "频道已解除绑定，任务已取消",
        "source_unfollowed" => "已取消关注该 X 账号，任务已取消",
        "channel_not_publishable" => "频道当前没有发布权限",
        "subscription_not_active" => "规则已暂停或删除",
        "delivery_preflight_timeout" => "发送前准备超时，消息没有发出",
        "delivery_scope_mismatch" => "频道或账号与当前规则不符，已跳过",
        "delivery_rule_mismatch" => "帖子不再符合当前规则，已跳过",
        "delivery_trial_pending" => "同一帖子的试发已发送或仍待核对，已跳过以免重复",
        "delivery_trial_sending" => "同一帖子正在试发，稍后再检查是否需要正式发送",
        "delivery_timeout_uncertain" => "发送超时，请先到频道核对",
        "telegram_network_uncertain" => "网络中断，无法确认 Telegram 是否已收到",
        "worker_reclaimed_processing_task" => "程序在发送途中中断，无法确认消息是否已发出",
        "delivery_result_uncertain" => "只收到部分回执或结果异常，请到频道核对",
        "delivery_invalid_receipts" => "回执记录异常，无法据此确认送达情况",
        "telegram_400" => "Telegram 拒绝了消息内容",
        "telegram_401" => "机器人令牌无效，请检查配置",
        "telegram_403" => "机器人已失去频道发布权限",
        "telegram_404" => "Telegram 找不到目标，请检查频道绑定",
        _ if code.starts_with("telegram_5") => "Telegram 服务异常，无法确认是否已发出",
        _ => "投递遇到问题，请查看详情",
    }
    .to_owned()
}
