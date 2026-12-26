//! 每条转发规则自己的内容偏好。旧规则没有偏好记录时照原样转发。

use anyhow::Result;
use rusqlite::{Connection, Transaction, params};

use crate::{
    clock,
    manage::{self, Actor},
    rules::{Kind, refuse, refuse_as},
    store::{Rule, audit, find, user_by_telegram, workspaces},
};

pub(crate) const CHANGED: &str = "规则或转发设置已变化，请重新打开规则核对。";
pub(crate) const NO_TRANSLATOR: &str = "运营者尚未配置翻译服务，暂时无法开启。";
pub(crate) const BODY: &str = "{text}";
const AUTHOR: &str = "{author}";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Preferences {
    pub(crate) include_words: String,
    pub(crate) exclude_words: String,
    pub(crate) template: String,
    pub translate: bool,
    pub(crate) revision: i64,
}

impl Default for Preferences {
    fn default() -> Self {
        Self {
            include_words: String::new(),
            exclude_words: String::new(),
            template: BODY.into(),
            translate: false,
            revision: 0,
        }
    }
}

impl Preferences {
    /// 匹配原文中的字面子串，排除优先。关键词在库里一行一个。
    pub fn matches(&self, text: &str) -> bool {
        if self.include_words.is_empty() && self.exclude_words.is_empty() {
            return true;
        }
        let text = text.to_lowercase();
        let hit = |words: &str| words.lines().any(|word| text.contains(&word.to_lowercase()));
        !hit(&self.exclude_words) && (self.include_words.is_empty() || hit(&self.include_words))
    }

    /// 只在模板字面量中插值，作者和原文里的花括号绝不二次展开。页脚由 compose 独立生成。
    pub fn render(&self, text: &str, author: &str) -> String {
        if self.template == BODY {
            return text.to_owned();
        }
        let Some((before, after)) = template_parts(&self.template) else { return text.to_owned() };
        format!("{}{text}{}", before.replace(AUTHOR, author), after.replace(AUTHOR, author))
    }
}

fn hidden(c: char) -> bool {
    (c.is_control() && c != '\n')
        || matches!(c, '\u{61c}' | '\u{200b}' | '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}' | '\u{feff}')
}

pub(crate) fn keywords(input: &str) -> Result<String, &'static str> {
    let mut words = Vec::new();
    for word in input.split([',', '，', '\n']).map(str::trim).filter(|word| !word.is_empty()) {
        if word.chars().count() > 40 || word.chars().any(hidden) {
            return Err("每个关键词最多 40 个字，请去掉隐藏字符后重试。");
        }
        if !words.contains(&word) {
            words.push(word);
        }
        if words.len() > 20 {
            return Err("最多设置 20 个关键词，请减少后重试。");
        }
    }
    if words.is_empty() {
        return Err("请输入关键词，或点「清空」取消限制。");
    }
    Ok(words.join("\n"))
}

fn template_parts(template: &str) -> Option<(&str, &str)> {
    let (before, after) = template.split_once(BODY)?;
    let valid = template.chars().count() <= 300
        && !template.chars().any(hidden)
        && template.matches(AUTHOR).count() <= 1
        && [before, after].iter().all(|part| !part.replace(AUTHOR, "").contains(['{', '}']));
    valid.then_some((before, after))
}

pub(crate) fn template(input: &str) -> Result<String, &'static str> {
    let value = input.trim().replace("\r\n", "\n");
    if template_parts(&value).is_none() {
        return Err("模板最多 300 个字，必须有一个 {text}，可加一个 {author}。请去掉其他花括号和隐藏字符。");
    }
    Ok(value)
}

/// 采集和投递只传已核实的规则编号。私聊管理另走 editable 核对身份、空间。
pub fn load(db: &Connection, rule_id: &str) -> Result<Preferences> {
    let sql = "SELECT include_words, exclude_words, template, translate, revision
               FROM rule_preferences WHERE subscription_id = ?1";
    Ok(find(db, sql, [rule_id], |row| {
        Ok(Preferences {
            include_words: row.get(0)?,
            exclude_words: row.get(1)?,
            template: row.get(2)?,
            translate: row.get(3)?,
            revision: row.get(4)?,
        })
    })?
    .unwrap_or_default())
}

pub(crate) fn editable(db: &Connection, actor: Actor, id: &str) -> Result<(Rule, Preferences)> {
    actor.must_manage()?;
    let user = user_by_telegram(db, actor.user.telegram_id)?.filter(|user| user.id == actor.user.id);
    let Some(user) = user else {
        return refuse_as(Kind::Denied, "身份已变化，请重新打开主菜单。");
    };
    if !user.admin && !workspaces(db, &user)?.iter().any(|s| s.id == actor.space && s.role.manages()) {
        return refuse_as(Kind::Denied, "你已没有这个空间的管理权限。");
    }
    let rule = manage::rule(db, actor, id)?;
    // 旧库的外键只关联频道编号，仍须核对频道和规则同属当前空间。
    manage::channel(db, actor, &rule.channel_id)?;
    Ok((rule, load(db, id)?))
}

/// 查询频道权限期间，另一位管理员可能已更改规则或撤销权限。在同一写事务内重新检查。
pub(crate) fn save(
    db: &Transaction,
    actor: Actor,
    seen: &Rule,
    next: &Preferences,
    translation_enabled: bool,
) -> Result<(Rule, Preferences)> {
    let (rule, previous) = editable(db, actor, &seen.id)?;
    if &rule != seen || previous.revision != next.revision {
        return refuse(CHANGED);
    }
    if next.translate && !previous.translate && !translation_enabled {
        return refuse(NO_TRANSLATOR);
    }
    db.execute(
        "INSERT INTO rule_preferences (subscription_id, include_words, exclude_words, template, translate, revision)
         VALUES (?1, ?2, ?3, ?4, ?5, 1)
         ON CONFLICT (subscription_id) DO UPDATE SET include_words = excluded.include_words,
            exclude_words = excluded.exclude_words, template = excluded.template,
            translate = excluded.translate, revision = rule_preferences.revision + 1",
        params![rule.id, next.include_words, next.exclude_words, next.template, next.translate],
    )?;
    // 旧库中 activated_at 可为空，必须保留原来的转发起点。
    db.execute(
        "UPDATE subscriptions SET activated_at = coalesce(activated_at, updated_at), updated_at = ?2
         WHERE id = ?1",
        params![rule.id, clock::now_text()],
    )?;
    audit(
        db,
        "subscription.preferences",
        Some(&actor.user.id),
        Some(actor.space),
        ("subscription", &rule.id),
    )?;
    Ok((manage::rule(db, actor, &rule.id)?, load(db, &rule.id)?))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        demo::{USER, World},
        store::{Role, Sender, ensure_personal_workspace, upsert_user},
    };

    #[test]
    fn 字面匹配多选一且排除优先() {
        let prefs = Preferences {
            include_words: keywords(" Rain ， 猫\nA.*B,猫").unwrap(),
            exclude_words: keywords("广告,SPAM").unwrap(),
            ..Preferences::default()
        };
        assert_eq!(prefs.include_words, "Rain\n猫\nA.*B");
        assert!(prefs.matches("today RAIN"));
        assert!(prefs.matches("小猫"));
        assert!(prefs.matches("a.*b"));
        assert!(!prefs.matches("a.....b"));
        assert!(!prefs.matches("rain spam"));
        assert!(!prefs.matches("小猫广告"));
        assert!(!prefs.matches(""));
        assert!(Preferences::default().matches(""));
        for invalid in [",，\n", "坏\u{202e}词", &"长".repeat(41)] {
            assert!(keywords(invalid).is_err());
        }
        assert!(keywords(&(1..=21).map(|i| i.to_string()).collect::<Vec<_>>().join(",")).is_err());
    }

    #[test]
    fn 只展开模板内的安全占位符且正文恰好一次() {
        let prefs = Preferences {
            template: template("来自 {author}\r\n{text}！").unwrap(),
            ..Preferences::default()
        };
        assert_eq!(prefs.render("{author} {text}", "{text}"), "来自 {text}\n{author} {text}！");
        for invalid in [
            "没有正文",
            "{text}{text}",
            "{author}{author}{text}",
            "{text}{unknown}",
            "{{text}}",
            "{au{text}thor}",
            "{text}\u{202e}",
            &format!("{}{{text}}", "长".repeat(295)),
        ] {
            assert!(template(invalid).is_err());
            let broken = Preferences { template: invalid.into(), ..Preferences::default() };
            assert_eq!(broken.render("保留", "作者"), "保留");
        }
    }

    #[tokio::test]
    async fn 管理操作隔离空间并在写入时重查身份() -> Result<()> {
        let world = World::new(false, true)?;
        world.set_up().await?;
        world.store.write(|db| {
            let user = user_by_telegram(db, USER)?.unwrap();
            let space = workspaces(db, &user)?.remove(0);
            let actor = Actor { user: &user, space: &space.id, role: space.role };
            let rule = Rule::all(db, actor.space)?.remove(0);
            let (_, prefs) = editable(db, actor, &rule.id)?;
            let sender =
                Sender { id: USER + 1, first_name: "另一位".into(), last_name: None, username: None };
            let other = upsert_user(db, &sender)?;
            ensure_personal_workspace(db, &other, &sender)?;
            let other_space = workspaces(db, &other)?.remove(0);
            let outsider = Actor { user: &other, space: &other_space.id, role: Role::Owner };
            assert!(editable(db, outsider, &rule.id).is_err());
            assert!(save(db, outsider, &rule, &prefs, false).is_err());
            db.execute("UPDATE telegram_channels SET workspace_id = ?1", [&other_space.id])?;
            assert!(editable(db, actor, &rule.id).is_err());
            db.execute("UPDATE telegram_channels SET workspace_id = ?1", [actor.space])?;
            db.execute("UPDATE workspace_members SET role = 'operator' WHERE user_id = ?1", [&user.id])?;
            assert!(save(db, actor, &rule, &prefs, false).is_err());
            assert_eq!(load(db, &rule.id)?, Preferences::default());
            Ok(())
        })
    }
}
