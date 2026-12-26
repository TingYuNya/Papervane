//! 菜单的基本元件。
//!
//! 按钮背后的动作只存在服务器内存里，发给 Telegram 的只是随机编号，伪造的点击没有意义。

use crate::{
    manage::Verdict,
    store::{Filters, Rule},
};

/// 用户能触发的全部动作。带 `confirmed` 的会先出确认页。
#[derive(Clone, Debug)]
pub enum Action {
    Home,
    Settings,
    Keys(super::pages::keys::KeyAction),
    Preferences(super::pages::preferences::PrefAction),
    Trial(super::pages::trial::TrialAction),
    Help,
    Status,
    Spaces { page: usize },
    SwitchSpace(String),

    Sources { page: usize },
    AddSource { channel: Option<String> },
    EnterSource { channel: Option<String> },
    CreateSource { username: String, channel: Option<String> },
    Source(String),
    ToggleSource { id: String, seen: String, confirmed: bool },
    Unfollow { id: String, seen: String, confirmed: bool },

    Channels { page: usize },
    Channel(String),
    Connect,
    Disconnect { id: String, seen: String, confirmed: bool },

    Rules { page: usize, only: Option<Only> },
    Rule(String),
    NewRule { source: Option<String>, channel: Option<String>, page: usize },
    EditRule(Box<Draft>),
    ReviewRule(Box<Draft>),
    SaveRule(Box<Draft>),
    ChangeRule { change: RuleChange, seen: Box<Rule>, confirmed: bool },

    Records { status: Option<&'static str>, trail: Vec<Cursor> },
    Record(String),
    Review { id: String, seen: String, verdict: Verdict, confirmed: bool },
}

/// 规则列表的筛选条件。
#[derive(Clone, Debug)]
pub enum Only {
    Source(String),
    Channel(String),
}

/// 还没保存的规则。`original` 有值表示正在编辑已有规则。
#[derive(Clone, Debug)]
pub struct Draft {
    pub source_id: String,
    pub username: String,
    pub channel_id: String,
    pub channel_title: String,
    pub filters: Filters,
    pub original: Option<Rule>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RuleChange {
    Pause,
    Resume,
    Delete,
}

/// 日志翻页位置：上一页最后一条的更新时间和编号。
pub type Cursor = (String, String);

#[derive(Clone, Debug)]
pub struct Button {
    pub label: String,
    pub action: Action,
}

pub fn btn(label: impl Into<String>, action: Action) -> Button {
    Button { label: label.into(), action }
}

#[derive(Clone, Debug, Default)]
pub struct Page {
    pub text: String,
    /// 仅一次性授权码使用。不会进入正文、回调数据或调试输出。
    pub copy_text: Option<crate::config::Secret>,
    pub rows: Vec<Vec<Button>>,
    /// 等用户打字时，收到的文字交给这个动作处理。
    pub prompt: Option<Action>,
}

impl Page {
    pub fn new(text: impl Into<String>) -> Self {
        Self { text: text.into(), ..Default::default() }
    }

    pub fn row(mut self, buttons: impl IntoIterator<Item = Button>) -> Self {
        let buttons: Vec<_> = buttons.into_iter().collect();
        if !buttons.is_empty() {
            self.rows.push(buttons);
        }
        self
    }

    pub fn ask(mut self, action: Action) -> Self {
        self.prompt = Some(action);
        self
    }
}

const PAGE_SIZE: usize = 6;

/// 取出当前页，并配好翻页按钮。
pub fn paginate<T>(items: &[T], page: usize, turn: impl Fn(usize) -> Action) -> (&[T], Vec<Button>) {
    let last = items.len().saturating_sub(1) / PAGE_SIZE;
    let page = page.min(last);
    let mut turns = Vec::new();
    if page > 0 {
        turns.push(btn("上一页", turn(page - 1)));
    }
    if page < last {
        turns.push(btn("下一页", turn(page + 1)));
    }
    let start = page * PAGE_SIZE;
    (&items[start..items.len().min(start + PAGE_SIZE)], turns)
}

/// 用户起的名字可能带换行或反转文字方向的字符，进菜单前压成一行普通文字。
pub fn clean(value: &str, limit: usize) -> String {
    let hidden = |c: char| {
        c.is_control()
            || matches!(c, '\u{200b}' | '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
    };
    let line: String = value.chars().map(|c| if hidden(c) { ' ' } else { c }).collect();
    let line = line.split_whitespace().collect::<Vec<_>>().join(" ");
    if line.chars().count() <= limit {
        return line;
    }
    line.chars().take(limit.saturating_sub(1)).chain(['…']).collect()
}

/// 编号前几位，用来区分同名频道和空间。
pub fn short(id: &str) -> &str {
    id.get(..6).unwrap_or(id)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 翻页越界会停在最后一页() {
        let items: Vec<_> = (0..13).collect();
        let turn = |page| Action::Sources { page };
        assert_eq!(paginate(&items, 0, turn).0, [0, 1, 2, 3, 4, 5]);
        let (last, turns) = paginate(&items, 99, turn);
        assert_eq!((last, turns.len()), (&[12][..], 1));
        assert!(paginate::<i32>(&[], 3, turn).0.is_empty());
    }

    #[test]
    fn 名字里的隐藏字符会去掉() {
        assert_eq!(clean("a\n\u{202e}b  c", 10), "a b c");
        assert_eq!(clean("一二三四五", 4), "一二三…");
    }
}
