//! 已保存规则的关键词、正文模板和普通翻译。输入只生成预览，确认后才落库。

use anyhow::Result;

use super::super::{
    Bot, Session,
    ui::{Action, Page, btn, clean},
};
use crate::{
    preferences::{self, BODY, CHANGED, NO_TRANSLATOR, Preferences},
    rules::refuse,
    store::{Followed, Rule, Store},
};

#[derive(Clone, Copy, Debug)]
pub(crate) enum Field {
    Include,
    Exclude,
    Template,
    Translate,
}

#[derive(Clone, Debug)]
pub(crate) struct Seen {
    id: String,
    updated_at: String,
    revision: i64,
}

#[derive(Clone, Debug)]
pub(crate) enum PrefAction {
    Menu(String),
    Edit(Seen, Field),
    Reset(Seen, Field),
    Save(Seen, Box<Preferences>),
}

fn back(id: &str) -> Action {
    Action::Preferences(PrefAction::Menu(id.to_owned()))
}

fn direction(rule: &Rule) -> String {
    format!("@{} → {}", rule.username, clean(&rule.channel_title, 24))
}

fn words(value: &str) -> String {
    if value.is_empty() { "不限".into() } else { value.replace('\n', "、") }
}

fn menu(rule: &Rule, prefs: &Preferences, enabled: bool, notice: &str) -> Page {
    let seen = Seen { id: rule.id.clone(), updated_at: rule.updated_at.clone(), revision: prefs.revision };
    let edit = |field| Action::Preferences(PrefAction::Edit(seen.clone(), field));
    let status = match (enabled, prefs.translate) {
        (true, true) => "已开启",
        (true, false) => "已关闭",
        (false, false) => "运营者尚未配置",
        (false, true) => "已开启，但服务未配置，暂不翻译",
    };
    let text = format!(
        "{notice}{}\n\n包含任一　{}\n排除任一　{}\n正文模板　{}\n普通翻译　{status}\n\n按原文匹配，不区分大小写，排除优先。",
        direction(rule),
        clean(&words(&prefs.include_words), 100),
        clean(&words(&prefs.exclude_words), 100),
        clean(&prefs.template, 100),
    );
    let mut page = Page::new(text)
        .row([btn("包含关键词", edit(Field::Include)), btn("排除关键词", edit(Field::Exclude))])
        .row([btn("编辑正文模板", edit(Field::Template))]);
    if enabled || prefs.translate {
        let label = if prefs.translate { "关闭普通翻译" } else { "开启普通翻译" };
        page = page.row([btn(label, edit(Field::Translate))]);
    }
    page.row([btn("返回规则详情", Action::Rule(rule.id.clone()))])
}

fn prompt(seen: Seen, field: Field, current: &str, notice: &str) -> Page {
    let keywords = "每行一个词，或用逗号分隔。最多 20 个，每个最多 40 个字。按字面匹配，不使用正则表达式。";
    let (label, hint, reset) = match field {
        Field::Template => (
            "正文模板",
            "发送正文模板，最多 300 个字。保留一个 {text} 代表正文，可加一个 {author} 代表作者显示名。\n例如　来自 {author}\n{text}\n\n署名、北京时间、原帖和机器人链接会自动附在后面。",
            "恢复默认模板",
        ),
        Field::Include => ("包含任一关键词才转发", keywords, "清空"),
        Field::Exclude => ("包含任一关键词就跳过", keywords, "清空"),
        Field::Translate => unreachable!(),
    };
    Page::new(format!("{notice}{label}\n当前设置　{current}\n\n{hint}"))
        .row([
            btn(reset, Action::Preferences(PrefAction::Reset(seen.clone(), field))),
            btn("取消", back(&seen.id)),
        ])
        .ask(Action::Preferences(PrefAction::Edit(seen, field)))
}

fn review(store: &Store, rule: &Rule, seen: Seen, field: Field, next: Preferences) -> Result<Page> {
    let detail = match field {
        Field::Include => format!("包含任一　{}", words(&next.include_words)),
        Field::Exclude => format!("排除任一　{}", words(&next.exclude_words)),
        Field::Template => {
            let source = store.read(|db| Followed::get(db, &rule.workspace_id, &rule.source_id))?;
            let author = source.map_or_else(|| "作者显示名".into(), |source| clean(&source.display_name, 255));
            format!("正文示例\n{}\n\n原有页脚保留。", next.render("这是一条示例正文", &author))
        }
        Field::Translate if next.translate => "开启普通翻译会把去掉附件短链的公开原文发送给运营者配置的本机翻译服务，译成简体中文。服务是否再向外部发送，请先向运营者确认。翻译超时仍转发原文。".into(),
        Field::Translate => "关闭普通翻译后，不再把这条规则的正文发给翻译服务。".into(),
    };
    let label = if matches!(field, Field::Translate) && next.translate {
        "同意外发并开启"
    } else {
        "确认保存"
    };
    Ok(Page::new(format!("{}\n\n{detail}", direction(rule))).row([
        btn(label, Action::Preferences(PrefAction::Save(seen, Box::new(next)))),
        btn("取消", back(&rule.id)),
    ]))
}

impl Bot {
    pub(in crate::bot) async fn preferences_page(
        &self,
        session: &Session,
        action: PrefAction,
        text: Option<&str>,
    ) -> Result<Page> {
        use PrefAction::*;
        let enabled = self.translation_enabled;
        let actor = session.actor();
        let read = |id: &str| self.store.read(|db| preferences::editable(db, actor, id));
        let checked = |seen: &Seen| {
            let (rule, prefs) = read(&seen.id)?;
            if rule.updated_at != seen.updated_at || prefs.revision != seen.revision {
                return refuse(CHANGED);
            }
            Ok((rule, prefs))
        };
        let (seen, field, reset) = match action {
            Menu(id) => {
                let (rule, prefs) = read(&id)?;
                return Ok(menu(&rule, &prefs, enabled, ""));
            }
            Save(seen, next) => {
                let (rule, _) = checked(&seen)?;
                self.require_publisher(session, &rule.channel_id).await?;
                let (rule, prefs) =
                    self.store.write(|db| preferences::save(db, actor, &rule, &next, enabled))?;
                return Ok(menu(&rule, &prefs, enabled, "✅ 已保存\n"));
            }
            Edit(seen, field) => (seen, field, false),
            Reset(seen, field) => (seen, field, true),
        };
        let (rule, mut prefs) = checked(&seen)?;
        let current = match field {
            Field::Include => &mut prefs.include_words,
            Field::Exclude => &mut prefs.exclude_words,
            Field::Template => &mut prefs.template,
            Field::Translate => {
                if !enabled && !prefs.translate {
                    return refuse(NO_TRANSLATOR);
                }
                prefs.translate = !prefs.translate;
                return review(&self.store, &rule, seen, field, prefs);
            }
        };
        let is_template = matches!(field, Field::Template);
        let ask = |notice: &str| {
            let shown = if current.is_empty() { "不限" } else { current.as_str() };
            prompt(seen.clone(), field, shown, notice)
        };
        *current = if reset {
            if is_template { BODY.to_owned() } else { String::new() }
        } else if let Some(input) = text {
            let parse = if is_template { preferences::template } else { preferences::keywords };
            match parse(input) {
                Ok(value) => value,
                Err(message) => return Ok(ask(&format!("{message}\n\n"))),
            }
        } else {
            return Ok(ask(""));
        };
        review(&self.store, &rule, seen, field, prefs)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::demo::World;

    #[tokio::test]
    async fn 普通翻译须配置和明确同意且可在停用服务后关闭() -> Result<()> {
        let mut world = World::new(true, false)?;
        world.set_up().await?;
        world.press("关键词").await?;
        assert!(world.last_reply().contains("尚未配置"));
        assert!(!world.screen().unwrap().2.iter().any(|(label, _)| label.contains("开启普通翻译")));
        world.bot.translation_enabled = true;
        world.press("返回规则详情").await?;
        world.press("关键词").await?;
        world.press("开启普通翻译").await?;
        assert!(world.last_reply().contains("公开原文发送给运营者配置的本机翻译服务"));
        let enabled = || {
            world.store.read(|db| {
                let id: String = db.query_row("SELECT id FROM subscriptions", [], |row| row.get(0))?;
                Ok(preferences::load(db, &id)?.translate)
            })
        };
        assert!(!enabled()?);
        world.press("同意外发并开启").await?;
        assert!(enabled()?);
        world.bot.translation_enabled = false;
        world.press("关闭普通翻译").await?;
        world.press("确认保存").await?;
        assert!(!enabled()?);
        assert!(world.channel_calls().is_empty());
        Ok(())
    }

    #[tokio::test]
    async fn 翻译服务在确认前撤掉不能强行开启() -> Result<()> {
        let mut world = World::new(true, false)?;
        world.bot.translation_enabled = true;
        world.set_up().await?;
        world.press("关键词").await?;
        world.press("开启普通翻译").await?;
        world.bot.translation_enabled = false;
        world.press("同意外发并开启").await?;
        assert_eq!(world.last_reply(), NO_TRANSLATOR);
        assert!(!world.store.read(|db| crate::store::exists(db, "SELECT 1 FROM rule_preferences", []))?);
        Ok(())
    }
}
