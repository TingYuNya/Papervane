//! 各个菜单页。每个文件管一类内容，都只做两件事：执行动作，返回下一页。

mod home;
pub(super) mod keys;
pub(super) mod preferences;
mod records;
mod rules;
mod sources;
pub(super) mod trial;

use anyhow::Result;

use super::{
    Bot, Session,
    ui::{Action, Page, btn},
};

impl Bot {
    pub(super) async fn page(&self, session: &Session, action: Action, text: Option<&str>) -> Result<Page> {
        use Action::*;
        let page = match action {
            Home | SwitchSpace(_) => return self.home(session),
            Help => home::help(),
            Settings => Page::new("⚙️ 设置\n在规则详情里可以设置关键词、模板和翻译。")
                .row([btn("🔑 管理员私钥", Keys(keys::KeyAction::Menu))])
                .row([btn("📋 转发规则", Rules { page: 0, only: None })]),
            Keys(action) => self.keys_page(session, action, text).await?,
            Preferences(action) => self.preferences_page(session, action, text).await?,
            Trial(action) => self.trial_page(session, action, text).await?,
            Status => self.status(session)?,
            Spaces { page } => home::spaces(session, page),

            Sources { page } => self.sources(session, page)?,
            AddSource { channel } => self.add_source(session, channel)?,
            EnterSource { channel } => self.enter_source(session, channel, text.unwrap_or_default())?,
            CreateSource { username, channel } => self.create_source(session, &username, channel).await?,
            Source(id) => self.source(session, &id, "")?,
            ToggleSource { id, seen, confirmed } => self.toggle_source(session, id, seen, confirmed)?,
            Unfollow { id, seen, confirmed } => self.unfollow(session, id, seen, confirmed)?,

            Channels { page } => self.channels(session, page)?,
            Channel(id) => self.channel(session, &id)?,
            Disconnect { id, seen, confirmed } => self.disconnect_page(session, id, seen, confirmed)?,
            Connect => unreachable!("绑定频道不走普通页面"),

            Rules { page, only } => self.rules(session, page, only)?,
            Rule(id) => self.rule(session, &id, "")?,
            NewRule { source, channel, page } => self.new_rule(session, source, channel, page)?,
            EditRule(draft) => rules::editor(*draft),
            ReviewRule(draft) => rules::review(session, *draft),
            SaveRule(draft) => self.save_rule(session, *draft).await?,
            ChangeRule { change, seen, confirmed } => {
                self.change_rule(session, change, *seen, confirmed).await?
            }

            Records { status, trail } => self.records(session, status, trail)?,
            Record(id) => self.record(session, &id, "")?,
            Review { id, seen, verdict, confirmed } => {
                self.review(session, id, seen, verdict, confirmed).await?
            }
        };
        Ok(page.row([btn("🏠 返回首页", Home)]))
    }
}
