//! 排版：把一条帖子拆成符合 Telegram 限制的若干条消息。

use std::sync::LazyLock;

use regex_lite::Regex;
use serde_json::{Value, json};
use unicode_segmentation::GraphemeCursor;

use crate::telegram::Upload;

const TEXT_LIMIT: usize = 4000;
const CAPTION_LIMIT: usize = 1000;
const ALBUM_LIMIT: usize = 10;

static LINK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)https?://[^\s<>]+").unwrap());

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Photo,
    Video,
    Animation,
}

impl Kind {
    pub fn name(self) -> &'static str {
        match self {
            Self::Photo => "photo",
            Self::Video => "video",
            Self::Animation => "animation",
        }
    }
}

#[derive(Clone, Debug)]
pub struct Attachment {
    pub kind: Kind,
    pub upload: Upload,
}

#[derive(Clone, Debug)]
pub struct Payload {
    pub chat_id: i64,
    pub text: String,
    pub author: String,
    pub published: String,
    pub post_url: String,
    pub bot_username: String,
    /// 正文优先：先发文字，再发附件。
    pub text_first: bool,
    pub media: Vec<Attachment>,
}

#[derive(Clone, Debug)]
pub struct Message {
    pub method: &'static str,
    pub params: Value,
    pub uploads: Vec<Upload>,
    /// 应当收到几个消息编号。相册里每张各有一个。
    pub expected: usize,
}

/// Telegram 按 UTF-16 计算长度，一个表情常占两格。
pub fn utf16_len(text: &str) -> usize {
    text.chars().map(char::len_utf16).sum()
}

/// 切分长文。优先在换行或空格处断开，不拆网址，也不拆组合表情。拼回去与原文完全一致。
pub fn split(text: &str, limit: usize) -> Vec<&str> {
    let mut chunks = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let mut used = 0;
        let overflow = rest.char_indices().find(|(_, c)| {
            used += c.len_utf16();
            used > limit
        });
        let Some((hard, _)) = overflow else {
            chunks.push(rest);
            break;
        };
        let mut end = hard.max(rest.chars().next().map_or(1, char::len_utf8));
        let link = LINK
            .find_iter(rest)
            .take_while(|link| link.start() < end)
            .find(|link| link.start() > 0 && link.end() > end && utf16_len(link.as_str()) <= limit);
        if let Some(link) = link {
            end = link.start();
        } else {
            // 只在后半段找自然断点，免得切出很碎的小段。
            let half = rest.floor_char_boundary(end / 2);
            let window = &rest[half..end];
            if let Some(at) = window.rfind('\n').or_else(|| window.rfind(' ')) {
                end = half + at + 1;
            }
        }
        let mut cursor = GraphemeCursor::new(end, rest.len(), true);
        if !cursor.is_boundary(rest, 0).unwrap_or(true) {
            end = cursor.prev_boundary(rest, 0).ok().flatten().filter(|at| *at > 0).unwrap_or(end);
        }
        let (chunk, tail) = rest.split_at(end);
        chunks.push(chunk);
        rest = tail;
    }
    chunks
}

/// 帖子底部的署名、时间和链接。附带的位置从页脚开头算起。
fn footer(payload: &Payload) -> (String, Vec<Value>) {
    let mut text = format!("— {}", payload.author);
    let mut entities = vec![json!({"type": "italic", "offset": 0, "length": utf16_len(&text)})];
    text.push_str(&format!("\n{}\n\n", payload.published));
    let mut link = |text: &mut String, label: &str, url: &str| {
        let (offset, length) = (utf16_len(text), utf16_len(label));
        entities.push(json!({"type": "text_link", "offset": offset, "length": length, "url": url}));
        text.push_str(label);
    };
    link(&mut text, "在 X 查看原帖", &payload.post_url);
    if !payload.bot_username.is_empty() {
        text.push_str("  ·  ");
        let name = &payload.bot_username;
        link(&mut text, &format!("@{name}"), &format!("https://t.me/{name}"));
    }
    (text, entities)
}

pub fn plan(payload: &Payload) -> Vec<Message> {
    let (footer, entities) = footer(payload);
    let footer_len = utf16_len(&footer);
    // 页脚总在一段文字的末尾，按总长倒推它的起点。
    let placed = |text: &str| -> Value {
        let start = utf16_len(text) - footer_len;
        let shift = |entity: &Value| {
            let mut entity = entity.clone();
            entity["offset"] = (start + entity["offset"].as_u64().unwrap_or(0) as usize).into();
            entity
        };
        entities.iter().map(shift).collect()
    };

    let mut chunks: Vec<String> = split(&payload.text, TEXT_LIMIT)
        .into_iter()
        .filter(|c| !c.trim().is_empty())
        .map(str::to_owned)
        .collect();
    let batches = batches(&payload.media);
    let mut caption = match chunks.first() {
        Some(body) => format!("{body}\n\n{footer}"),
        None => footer.clone(),
    };
    // 动图不能进相册，会单独成条。这种混排时先发文字，说明才不会只挂在第一张上。
    let mixed = batches.len() > 1 && payload.media.iter().any(|item| item.kind == Kind::Animation);
    let on_media = !batches.is_empty()
        && chunks.len() <= 1
        && utf16_len(&caption) <= CAPTION_LIMIT
        && (chunks.is_empty() || (!payload.text_first && !mixed));

    let mut messages = Vec::new();
    if !on_media {
        match chunks.last_mut() {
            Some(last) if utf16_len(last) + 2 + footer_len <= TEXT_LIMIT => {
                last.push_str(&format!("\n\n{footer}"))
            }
            _ => chunks.push(footer.clone()),
        }
        let last = chunks.len() - 1;
        for (index, chunk) in chunks.iter().enumerate() {
            let mut params = json!({
                "chat_id": payload.chat_id, "text": chunk, "link_preview_options": {"is_disabled": true},
            });
            if index == last {
                params["entities"] = placed(chunk);
            }
            messages.push(Message { method: "sendMessage", params, uploads: Vec::new(), expected: 1 });
        }
        caption.clear();
    }

    for (index, batch) in batches.into_iter().enumerate() {
        let mut fields = json!({});
        if index == 0 && !caption.is_empty() {
            fields = json!({"caption": caption, "caption_entities": placed(&caption)});
        }
        messages.push(media_message(payload.chat_id, batch, fields));
    }
    messages
}

fn media_message(chat_id: i64, batch: &[Attachment], mut fields: Value) -> Message {
    if let [single] = batch {
        fields["chat_id"] = chat_id.into();
        let upload = Upload { field: single.kind.name().into(), ..single.upload.clone() };
        let method = match single.kind {
            Kind::Photo => "sendPhoto",
            Kind::Video => "sendVideo",
            Kind::Animation => "sendAnimation",
        };
        return Message { method, params: fields, uploads: vec![upload], expected: 1 };
    }
    let mut uploads = Vec::new();
    let mut items = Vec::new();
    for (index, item) in batch.iter().enumerate() {
        let field = format!("file{index}");
        // 说明文字只写在第一张上，Telegram 才会把它显示为整个相册的说明。
        let mut entry = if index == 0 { fields.take() } else { json!({}) };
        entry["type"] = item.kind.name().into();
        entry["media"] = format!("attach://{field}").into();
        items.push(entry);
        uploads.push(Upload { field, ..item.upload.clone() });
    }
    let params = json!({"chat_id": chat_id, "media": items});
    Message { method: "sendMediaGroup", params, uploads, expected: batch.len() }
}

/// 照片和视频每 10 个一组，动图单独发，先后次序不变。
fn batches(media: &[Attachment]) -> Vec<&[Attachment]> {
    media
        .chunk_by(|a, b| a.kind != Kind::Animation && b.kind != Kind::Animation)
        .flat_map(|run| run.chunks(ALBUM_LIMIT))
        .collect()
}

#[cfg(test)]
pub mod tests {
    use super::*;

    pub fn attachment(kind: Kind) -> Attachment {
        // 测试只看排版，不读内容，随便打开一个现成文件即可。
        let file = std::fs::File::open(concat!(env!("CARGO_MANIFEST_DIR"), "/Cargo.toml")).unwrap();
        let upload = Upload {
            field: String::new(),
            file: file.into(),
            name: "a.jpg".into(),
            mime: "image/jpeg",
            size: 1,
        };
        Attachment { kind, upload }
    }

    pub fn payload(text: &str, kinds: &[Kind]) -> Payload {
        Payload {
            chat_id: -1001,
            text: text.into(),
            author: "小猫 · X / cat".into(),
            published: "发布于 2026-12-23 09:02 北京时间".into(),
            post_url: "https://x.com/cat/status/1".into(),
            bot_username: "demo_bot".into(),
            text_first: false,
            media: kinds.iter().copied().map(attachment).collect(),
        }
    }

    fn methods(payload: &Payload) -> Vec<&'static str> {
        plan(payload).iter().map(|message| message.method).collect()
    }

    /// 按 Telegram 的算法取出某个标注覆盖的文字。
    fn covered(text: &str, entity: &Value) -> String {
        let units: Vec<u16> = text.encode_utf16().collect();
        let start = entity["offset"].as_u64().unwrap() as usize;
        String::from_utf16(&units[start..start + entity["length"].as_u64().unwrap() as usize]).unwrap()
    }

    #[test]
    fn 切分不丢字不拆网址不拆表情() {
        let family = "👨‍👩‍👧‍👦";
        let link = "https://example.com/abcdefghij";
        let text = format!("{}{family}{family} 说明\n{link} 结尾{}", "字".repeat(37), "e\u{301}".repeat(60));
        for limit in 40..90 {
            let chunks = split(&text, limit);
            assert_eq!(chunks.concat(), text);
            assert!(chunks.iter().all(|c| utf16_len(c) <= limit), "{limit}");
            assert_eq!(chunks.iter().filter(|c| c.contains(link)).count(), 1, "{limit}");
            assert_eq!(chunks.iter().map(|c| c.matches(family).count()).sum::<usize>(), 2, "{limit}");
            assert!(chunks.iter().all(|c| !c.starts_with('\u{301}')), "{limit}");
        }
        assert!(split("", 10).is_empty());
        assert_eq!(split("😀😀", 1).concat(), "😀😀");
    }

    #[test]
    fn 短文合进附件说明且链接位置准确() {
        let messages = plan(&payload("你好😀", &[Kind::Photo, Kind::Video]));
        assert_eq!(messages.len(), 1);
        let first = &messages[0].params["media"][0];
        let caption = first["caption"].as_str().unwrap();
        let labels: Vec<_> =
            first["caption_entities"].as_array().unwrap().iter().map(|e| covered(caption, e)).collect();
        assert_eq!(labels, ["— 小猫 · X / cat", "在 X 查看原帖", "@demo_bot"]);
        assert!(messages[0].params["media"][1].get("caption").is_none());
        assert_eq!(messages[0].expected, 2);
    }

    #[test]
    fn 各种排版顺序() {
        use Kind::*;
        assert_eq!(methods(&payload("字", &[])), ["sendMessage"]);
        assert_eq!(methods(&payload("字", &[Photo])), ["sendPhoto"]);
        assert_eq!(methods(&payload("", &[Video])), ["sendVideo"]);
        assert_eq!(methods(&payload("字", &[Animation])), ["sendAnimation"]);
        assert_eq!(methods(&payload(&"字".repeat(1000), &[Photo])), ["sendMessage", "sendPhoto"]);
        assert_eq!(methods(&payload("字", &[Photo; 12])), ["sendMediaGroup", "sendMediaGroup"]);
        assert_eq!(
            methods(&payload("字", &[Photo, Animation, Photo])),
            ["sendMessage", "sendPhoto", "sendAnimation", "sendPhoto"]
        );
        let first = Payload { text_first: true, ..payload("字", &[Photo]) };
        assert_eq!(methods(&first), ["sendMessage", "sendPhoto"]);
    }

    #[test]
    fn 长文页脚只在最后一段出现一次() {
        let messages = plan(&payload(&"长".repeat(9000), &[]));
        let texts: Vec<_> = messages.iter().map(|m| m.params["text"].as_str().unwrap()).collect();
        assert_eq!(texts.iter().filter(|t| t.contains("在 X 查看原帖")).count(), 1);
        assert!(texts.last().unwrap().ends_with("@demo_bot"));
        assert!(texts.iter().all(|t| utf16_len(t) <= 4000));
        assert!(messages[0].params.get("entities").is_none());
    }
}
