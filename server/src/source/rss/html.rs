//! 把 RSS 里的一小段网页变成纯文字，顺便收集图片、视频和引用链接。只认常见标签，不执行任何内容。

use std::sync::LazyLock;

use regex_lite::Regex;

use super::content;

static ATTRIBUTE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"([A-Za-z][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))"#).unwrap()
});
static ENTITY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"&(#[xX]?[0-9A-Fa-f]{1,6}|[a-z]{2,6});").unwrap());
static SPACES: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[ \t\u{a0}]+").unwrap());

#[derive(Default)]
pub struct Embed {
    pub url: String,
    pub video: bool,
    pub alt: String,
}

#[derive(Default)]
pub struct Parsed {
    pub text: String,
    /// 不含引用块里的附件，那些属于别人的帖子。
    pub media: Vec<Embed>,
    /// 引用块里的链接。
    pub links: Vec<String>,
}

pub fn decode(text: &str) -> String {
    let named = |name: &str| match name {
        "amp" => Some('&'),
        "lt" => Some('<'),
        "gt" => Some('>'),
        "quot" => Some('"'),
        "apos" => Some('\''),
        "nbsp" => Some(' '),
        _ => {
            let digits = name.strip_prefix('#')?;
            let code = match digits.strip_prefix(['x', 'X']) {
                Some(hex) => u32::from_str_radix(hex, 16),
                None => digits.parse(),
            };
            code.ok().and_then(char::from_u32).filter(|c| *c != '\0')
        }
    };
    let replace = |found: &regex_lite::Captures| match named(&found[1]) {
        Some(symbol) => symbol.to_string(),
        None => found[0].to_owned(),
    };
    ENTITY.replace_all(text, replace).into_owned()
}

/// 标签在哪里结束。引号里的「>」不算。
fn tag_end(rest: &str) -> Option<usize> {
    let mut quote = None;
    for (at, symbol) in rest.char_indices() {
        match (quote, symbol) {
            (None, '>') => return Some(at),
            (None, '"' | '\'') => quote = Some(symbol),
            (Some(open), _) if open == symbol => quote = None,
            _ => {}
        }
    }
    None
}

pub fn parse(source: &str) -> Parsed {
    let mut result = Parsed::default();
    let mut text = String::new();
    // 没闭合的标签，以及它是不是引用块。
    let mut open: Vec<(String, bool)> = Vec::new();
    let mut anchor: Option<(String, usize)> = None;
    let mut rest = source;
    while let Some(at) = rest.find('<') {
        text.push_str(&decode(&rest[..at]));
        rest = &rest[at + 1..];
        if let Some(comment) = rest.strip_prefix("!--") {
            rest = comment.find("-->").map_or("", |end| &comment[end + 3..]);
            continue;
        }
        let Some(end) = tag_end(rest) else { break };
        let (inside, after) = (&rest[..end], &rest[end + 1..]);
        rest = after;
        let closing = inside.starts_with('/');
        let name = inside.trim_start_matches('/').split(|c: char| !c.is_ascii_alphanumeric()).next();
        let name = name.unwrap_or_default().to_ascii_lowercase();
        if name.is_empty() {
            continue;
        }
        if closing {
            close(&name, &mut text, &mut open, &mut anchor, &mut result);
            continue;
        }
        if matches!(name.as_str(), "script" | "style") {
            let end = rest.to_ascii_lowercase().find(&format!("</{name}")).unwrap_or(rest.len());
            rest = &rest[end..];
            continue;
        }
        let attribute = |wanted: &str| {
            let mut found = ATTRIBUTE.captures_iter(inside).filter(|a| a[1].eq_ignore_ascii_case(wanted));
            let value = found.next().and_then(|a| a.get(2).or(a.get(3)).or(a.get(4)));
            value.map(|value| decode(value.as_str())).unwrap_or_default()
        };
        let quoted = open.iter().any(|(_, quote)| *quote);
        match name.as_str() {
            "br" | "hr" => text.push('\n'),
            "img" | "video" | "source" => {
                let url = attribute("src");
                if !quoted && !url.is_empty() {
                    result.media.push(Embed { url, video: name != "img", alt: attribute("alt") });
                }
            }
            "a" => anchor = Some((attribute("href"), text.len())),
            _ => {}
        }
        if !matches!(name.as_str(), "br" | "hr" | "img" | "source" | "input" | "link" | "meta") {
            let quote = name == "blockquote" || attribute("class").contains("quote");
            if quote {
                text.push('\n');
            }
            open.push((name, quote));
        }
    }
    text.push_str(&decode(rest));

    let text = text.replace(['\r', '\0'], "");
    let lines: Vec<_> = text.split('\n').map(|line| SPACES.replace_all(line.trim(), " ")).collect();
    let mut blank = 0;
    for line in lines {
        blank = if line.is_empty() { blank + 1 } else { 0 };
        if blank < 2 {
            result.text.push_str(&line);
            result.text.push('\n');
        }
    }
    result.text = result.text.trim().to_owned();
    result
}

fn close(
    name: &str,
    text: &mut String,
    open: &mut Vec<(String, bool)>,
    anchor: &mut Option<(String, usize)>,
    result: &mut Parsed,
) {
    if name == "a"
        && let Some((href, start)) = anchor.take()
    {
        let label = text[start..].trim().to_owned();
        if open.iter().any(|(_, quote)| *quote) {
            result.links.push(href.clone());
        }
        // 显示的是缩短过的网址时换成完整的，其他文字后面补上网址。
        if let Some(href) = content::web_link(&href).filter(|_| !label.starts_with(['@', '#'])) {
            let short = label.trim_end_matches('…');
            if short.is_empty() || href.contains(short) {
                text.truncate(start);
                text.push_str(&href);
            } else {
                text.push_str(&format!(" ({href})"));
            }
        }
    }
    if matches!(name, "p" | "div" | "blockquote" | "li" | "tr" | "h1" | "h2" | "h3") {
        text.push('\n');
    }
    if let Some(at) = open.iter().rposition(|(known, _)| known == name) {
        open.truncate(at);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 转成文字并收集附件() {
        let parsed = parse(
            r##"<p>看 <a href="https://a.example/long/path">a.example/long…</a> 和 <a href="https://n.example/t">#猫</a></p>
            <script>alert("<p>")</script><!-- 注释 --><video src="https://v.example/a.mp4" poster="x>y"></video>
            <blockquote>别人说 <a href="https://x.com/o/status/5">原帖</a><img src="https://q.example/q.jpg"></blockquote>&#x732b;"##,
        );
        assert!(parsed.text.starts_with("看 https://a.example/long/path 和 #猫"), "{}", parsed.text);
        assert!(
            !parsed.text.contains("alert") && !parsed.text.contains("注释") && parsed.text.ends_with('猫')
        );
        assert_eq!(parsed.links, ["https://x.com/o/status/5"]);
        assert!(parsed.media.len() == 1 && parsed.media[0].video);
    }

    #[test]
    fn 残缺的标签不会出错() {
        for source in ["<", "a<b", "<a href='x", "</p></a>", "<p", "&#xFFFFFF; &nope;", "<!--"] {
            parse(source);
        }
    }
}
