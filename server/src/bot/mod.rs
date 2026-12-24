//! 机器人私聊管理，也就是「直连」：不装网页也能完成全部日常操作。
//!
//! 收到更新后的顺序：验明是本人私聊 → 防刷 → 准入 → 找到按钮对应的动作 → 生成页面。

mod binding;
mod gate;
mod pages;
mod ui;

use std::{
    collections::HashMap,
    sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use anyhow::{Context as _, Result};
use rand::{Rng, distr::Alphanumeric};
use regex_lite::Regex;
use rusqlite::params;
use serde_json::{Value, json};
use tokio::time::Instant;

use crate::{
    clock,
    config::JoinGate,
    manage::Actor,
    rules::{Refused, refuse},
    source::PostSource,
    store::{
        Role, Sender, Store, User, Workspace, ensure_personal_workspace, find, upsert_user, user_by_telegram,
        workspaces,
    },
    telegram::{Telegram, TelegramError},
};
use gate::{Limiter, Pace};
use ui::{Action, Page};

const SERVICE: &str = "telegram-bot";
const VIEW_TTL: Duration = Duration::from_secs(600);
const MAX_VIEWS: usize = 2048;
const CHECK_JOINED: &str = "membership.check";
const STALE: &str = "这页已失效，请点下方「主菜单」重新打开。";
const UNCONFIRMED: &str = "这次操作的结果没能确认。请先打开对应列表核对，不要急着重复提交。";

/// 输入框下方的常驻按钮。
static NAVIGATION: [[(&str, Action); 3]; 2] = [
    [
        ("🏠 主菜单", Action::Home),
        ("𝕏 账号", Action::Sources { page: 0 }),
        ("📡 频道", Action::Channels { page: 0 }),
    ],
    [
        ("📋 规则", Action::Rules { page: 0, only: None }),
        ("📊 日志", Action::Records { status: None, trail: Vec::new() }),
        ("🩺 状态", Action::Status),
    ],
];

static SECRET: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\bbearer\s+\S|[0-9]{5,}:[A-Za-z0-9_-]{20,}|pvadmin_|[A-Za-z0-9_%-]{43,}").unwrap()
});

#[derive(Clone, Debug)]
pub struct Identity {
    pub id: i64,
    pub username: String,
}

/// 某个用户眼前的菜单。新菜单一出，旧按钮全部作废。
struct View {
    message_id: i64,
    space_id: String,
    choices: HashMap<String, Action>,
    prompt: Option<Action>,
    expires: Instant,
}

/// 生成页面所需的身份信息，每次操作都重新查一遍。
struct Session {
    user: User,
    space: Workspace,
    spaces: Vec<Workspace>,
}

impl Session {
    fn role(&self) -> Role {
        self.space.role
    }

    fn actor(&self) -> Actor<'_> {
        Actor { user: &self.user, space: &self.space.id, role: self.space.role }
    }

    fn must_manage(&self) -> Result<()> {
        self.actor().must_manage()
    }
}

pub struct Bot {
    store: Arc<Store>,
    telegram: Arc<dyn Telegram>,
    source: Arc<dyn PostSource>,
    me: Identity,
    join_gate: Option<JoinGate>,
    views: Mutex<HashMap<i64, View>>,
    limiter: Mutex<Limiter>,
}

/// 向 Telegram 确认机器人身份。
pub async fn identify(telegram: &dyn Telegram) -> Result<Identity, TelegramError> {
    let me = telegram.call("getMe", json!({}), Vec::new()).await?;
    match (me["id"].as_i64(), me["username"].as_str()) {
        (Some(id), Some(username)) => Ok(Identity { id, username: username.to_owned() }),
        _ => Err(TelegramError::Unknown { status: None }),
    }
}

impl Bot {
    pub fn new(
        store: Arc<Store>,
        telegram: Arc<dyn Telegram>,
        source: Arc<dyn PostSource>,
        me: Identity,
        join_gate: Option<JoinGate>,
    ) -> Self {
        Self { store, telegram, source, me, join_gate, views: Mutex::default(), limiter: Mutex::default() }
    }

    fn views(&self) -> MutexGuard<'_, HashMap<i64, View>> {
        self.views.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// 取一批更新并逐条处理。每条处理完就记下进度，重启不会重复执行。
    pub async fn poll(&self) -> Result<(), TelegramError> {
        let lost = |_| TelegramError::Unknown { status: None };
        let offset: i64 = self
            .store
            .read(|db| {
                let sql = "SELECT next_update_id FROM bot_poll_states WHERE service_name = ?1";
                Ok(find(db, sql, [SERVICE], |row| row.get(0))?.unwrap_or(0))
            })
            .map_err(lost)?;
        let query = json!({
            "offset": offset, "timeout": 30, "allowed_updates": ["message", "my_chat_member", "callback_query"],
        });
        let updates = self.telegram.call("getUpdates", query, Vec::new()).await?;
        for update in updates.as_array().map_or(&[][..], Vec::as_slice) {
            let Some(id) = update["update_id"].as_i64().filter(|id| *id >= offset) else { continue };
            if self.handle(update).await.is_err() {
                // 不记录内容，只留编号。
                log::warn!("更新 {id} 没有处理完，已跳过");
            }
            self.store
                .write(|db| {
                    db.execute(
                        "INSERT INTO bot_poll_states (service_name, next_update_id, updated_at) VALUES (?1, ?2, ?3)
                         ON CONFLICT (service_name) DO UPDATE SET next_update_id = excluded.next_update_id,
                         updated_at = excluded.updated_at",
                        params![SERVICE, id + 1, clock::now_text()],
                    )?;
                    Ok(())
                })
                .map_err(lost)?;
        }
        Ok(())
    }

    pub async fn handle(&self, update: &Value) -> Result<()> {
        if update["my_chat_member"].is_object() {
            return self.rights_changed(&update["my_chat_member"]).await;
        }
        let callback = &update["callback_query"];
        let is_callback = callback.is_object();
        let message = if is_callback { &callback["message"] } else { &update["message"] };
        let from = if is_callback { &callback["from"] } else { &message["from"] };
        let Some(sender) = private_sender(&message["chat"], from) else { return Ok(()) };
        // 按钮必须长在机器人自己发的消息上，转发来的不算。
        if is_callback && (message["from"]["id"] != self.me.id || forwarded(message)) {
            return Ok(());
        }
        let pace = self.limiter.lock().unwrap_or_else(PoisonError::into_inner).check(sender.id);
        match pace {
            Pace::Normal => {}
            Pace::Warn => return self.notice(sender.id, "操作太快了，请等 10 秒再试。").await,
            Pace::Drop => return Ok(()),
        }
        if !self.admit(&sender, callback).await? {
            return Ok(());
        }
        if is_callback { self.pressed(&sender, callback).await } else { self.message(&sender, message).await }
    }

    /// 准入检查。首次通过时建立个人空间。
    async fn admit(&self, sender: &Sender, callback: &Value) -> Result<bool> {
        let gate = self.join_gate.as_ref();
        let known = self.store.read(|db| {
            let Some(user) = user_by_telegram(db, sender.id)? else { return Ok(false) };
            gate::admitted(db, &user, gate, self.me.id)
        })?;
        if known {
            self.store.write(|db| {
                let user = upsert_user(db, sender)?;
                if workspaces(db, &user)?.is_empty() {
                    ensure_personal_workspace(db, &user, sender)?;
                }
                Ok(())
            })?;
            return Ok(true);
        }
        let Some(gate) = gate else {
            self.send(sender.id, json!({"text": "这个机器人目前只供受邀成员使用。"})).await?;
            return Ok(false);
        };
        if let Some(id) = callback["id"].as_str() {
            self.answer(id, "正在核验…").await?;
        }
        let missing = gate::missing(self.telegram.as_ref(), gate, sender.id).await;
        let (text, mut rows) = match missing {
            Some(rows) if rows.is_empty() => {
                self.store.write(|db| {
                    let user = upsert_user(db, sender)?;
                    ensure_personal_workspace(db, &user, sender)?;
                    gate::remember(db, &user, gate, self.me.id)
                })?;
                self.open(sender, Action::Home, true).await?;
                return Ok(false);
            }
            Some(rows) => ("首次使用请先加入下面的频道和群聊，再点「验证加入」。", rows),
            None => ("暂时无法核验，请稍后重试。若一直失败，请联系运营者。", Vec::new()),
        };
        rows.push(json!([{"text": "✅ 验证加入", "callback_data": CHECK_JOINED}]));
        self.send(sender.id, json!({"text": text, "reply_markup": {"inline_keyboard": rows}})).await?;
        Ok(false)
    }

    async fn message(&self, sender: &Sender, message: &Value) -> Result<()> {
        if message["chat_shared"].is_object() {
            if forwarded(message) {
                return Ok(());
            }
            return self.channel_picked(sender, &message["chat_shared"]).await;
        }
        let Some(text) = message["text"].as_str().map(str::trim).filter(|text| !text.is_empty()) else {
            return Ok(());
        };
        if SECRET.is_match(text) {
            self.views().remove(&sender.id);
            let target = json!({"chat_id": sender.id, "message_id": message["message_id"]});
            let removed = self.telegram.call("deleteMessage", target, Vec::new()).await.is_ok();
            let hint = if removed { "已删除该消息" } else { "请手动删除该消息" };
            let text = format!("疑似误发了密钥或令牌，{hint}，操作已取消。若它仍然有效，请立即更换。");
            return self.notice(sender.id, &text).await;
        }
        let shortcut = NAVIGATION.iter().flatten().find(|(label, _)| *label == text);
        let action = match shortcut {
            Some((_, action)) => Some(action.clone()),
            None if text.starts_with('/') => {
                let command = text.split([' ', '@']).next().unwrap_or_default().to_lowercase();
                Some(match command.as_str() {
                    "/start" | "/menu" | "/panel" | "/cancel" => Action::Home,
                    "/sources" => Action::Sources { page: 0 },
                    "/channels" => Action::Channels { page: 0 },
                    "/connect" => Action::Connect,
                    "/rules" => Action::Rules { page: 0, only: None },
                    "/records" => Action::Records { status: None, trail: Vec::new() },
                    "/spaces" => Action::Spaces { page: 0 },
                    "/status" => Action::Status,
                    _ => Action::Help,
                })
            }
            None => matches!(text, "返回首页" | "取消" | "主菜单" | "开始").then_some(Action::Home),
        };
        if let Some(action) = action {
            let restore = shortcut.is_none();
            return self.open(sender, action, restore).await;
        }

        // 普通文字只在机器人正等着输入时才处理。
        let prompt = self.views().get_mut(&sender.id).filter(|v| v.expires > Instant::now()).and_then(|v| {
            v.choices.clear();
            v.prompt.take()
        });
        match prompt {
            Some(_) if forwarded(message) => self.notice(sender.id, "请直接输入，不接受转发的消息。").await,
            Some(action) => self.run(sender, action, Some(text), None).await,
            None => self.notice(sender.id, "请点菜单操作。").await,
        }
    }

    /// 从常驻按钮或命令打开页面。`restore` 表示要重新铺出常驻按钮。
    async fn open(&self, sender: &Sender, action: Action, restore: bool) -> Result<()> {
        if let Some(view) = self.views().get_mut(&sender.id) {
            view.choices.clear();
            view.prompt = None;
        }
        self.cancel_binding(sender.id)?;
        if restore {
            self.send(sender.id, json!({"text": "常用功能在输入框下方。", "reply_markup": keyboard()}))
                .await?;
        }
        self.run(sender, action, None, None).await
    }

    async fn pressed(&self, sender: &Sender, callback: &Value) -> Result<()> {
        let (Some(id), Some(data)) = (callback["id"].as_str(), callback["data"].as_str()) else {
            return Ok(());
        };
        let message_id = callback["message"]["message_id"].as_i64();
        // 按钮用一次就作废，连点两下不会执行两遍。
        let action = self.views().get_mut(&sender.id).and_then(|view| {
            let usable = Some(view.message_id) == message_id && view.expires > Instant::now();
            let action = if usable { view.choices.remove(data) } else { None }?;
            view.choices.clear();
            view.prompt = None;
            Some(action)
        });
        let Some(action) = action else { return self.answer(id, STALE).await };
        self.answer(id, if matches!(action, Action::CreateSource { .. }) { "正在查询…" } else { "" }).await?;
        self.run(sender, action, None, message_id).await
    }

    async fn run(
        &self,
        sender: &Sender,
        action: Action,
        text: Option<&str>,
        edit: Option<i64>,
    ) -> Result<()> {
        let result = async {
            let session = self.session(sender, &action)?;
            if matches!(action, Action::Connect) {
                return self.ask_channel(sender, &session).await;
            }
            let page = self.page(&session, action, text).await?;
            self.publish(sender.id, &session, page, edit).await
        }
        .await;
        let Err(error) = result else { return Ok(()) };
        if let Some(refused) = error.downcast_ref::<Refused>() {
            return self.notice(sender.id, &refused.0).await;
        }
        log::error!("菜单操作没有完成，请检查数据文件与网络");
        self.notice(sender.id, UNCONFIRMED).await
    }

    fn session(&self, sender: &Sender, action: &Action) -> Result<Session> {
        let wanted = match action {
            Action::SwitchSpace(id) => Some(id.clone()),
            _ => self.views().get(&sender.id).map(|view| view.space_id.clone()),
        };
        self.store.read(|db| {
            let user = user_by_telegram(db, sender.id)?.context("用户不存在")?;
            let spaces = workspaces(db, &user)?;
            let space = spaces.iter().find(|space| Some(&space.id) == wanted.as_ref()).or(spaces.first());
            let Some(space) = space.cloned() else {
                return refuse("你还没有可用的空间，请联系运营者。");
            };
            Ok(Session { user, space, spaces })
        })
    }

    async fn publish(&self, chat_id: i64, session: &Session, page: Page, edit: Option<i64>) -> Result<()> {
        let mut choices = HashMap::new();
        let mut rows = Vec::new();
        for row in page.rows {
            let mut buttons = Vec::new();
            for button in row {
                let key: String = rand::rng().sample_iter(Alphanumeric).take(20).map(char::from).collect();
                buttons.push(json!({"text": button.label, "callback_data": key}));
                choices.insert(key, button.action);
            }
            rows.push(Value::Array(buttons));
        }
        // 只有一个空间时不必反复提它的名字。
        let title = if session.spaces.len() > 1 {
            format!("〔{} · {}〕\n", ui::clean(&session.space.name, 24), ui::short(&session.space.id))
        } else {
            String::new()
        };
        let text: String = format!("{title}{}", page.text).chars().take(3000).collect();
        let mut body = json!({
            "chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": true},
            "reply_markup": {"inline_keyboard": rows},
        });
        let mut message_id = None;
        if let Some(id) = edit {
            body["message_id"] = id.into();
            match self.telegram.call("editMessageText", body.clone(), Vec::new()).await {
                // 太旧的消息不能编辑，另发一条。
                Err(TelegramError::Rejected { code: 400, .. }) => {}
                _ => message_id = Some(id),
            }
            body.as_object_mut().expect("上面构造的是对象").remove("message_id");
        }
        let message_id = match message_id {
            Some(id) => id,
            None => self.send(chat_id, body).await?["message_id"].as_i64().unwrap_or(0),
        };
        let mut views = self.views();
        if views.len() >= MAX_VIEWS {
            views.retain(|_, view| view.expires > Instant::now());
        }
        let view = View {
            message_id,
            space_id: session.space.id.clone(),
            choices,
            prompt: page.prompt,
            expires: Instant::now() + VIEW_TTL,
        };
        views.insert(chat_id, view);
        Ok(())
    }

    /// 发私聊消息。界面消息丢了用户再点一次即可，不影响频道内容。
    async fn send(&self, chat_id: i64, mut body: Value) -> Result<Value> {
        body["chat_id"] = chat_id.into();
        self.telegram
            .call("sendMessage", body, Vec::new())
            .await
            .map_err(|_| anyhow::anyhow!("私聊消息未送达"))
    }

    async fn notice(&self, chat_id: i64, text: &str) -> Result<()> {
        self.send(chat_id, json!({"text": text, "reply_markup": keyboard()})).await.map(|_| ())
    }

    async fn answer(&self, id: &str, text: &str) -> Result<()> {
        // 提示气泡可有可无，失败不影响后续操作。
        let _ = self
            .telegram
            .call("answerCallbackQuery", json!({"callback_query_id": id, "text": text}), Vec::new())
            .await;
        Ok(())
    }
}

fn keyboard() -> Value {
    let rows: Vec<Vec<Value>> =
        NAVIGATION.iter().map(|row| row.iter().map(|(label, _)| json!({"text": label})).collect()).collect();
    json!({"keyboard": rows, "resize_keyboard": true, "is_persistent": true})
}

fn forwarded(message: &Value) -> bool {
    ["forward_origin", "forward_date", "via_bot", "sender_chat"].iter().any(|key| !message[key].is_null())
}

/// 只接受真人在与机器人的私聊里发来的内容。
fn private_sender(chat: &Value, from: &Value) -> Option<Sender> {
    let id = from["id"].as_i64().filter(|id| (1..1 << 52).contains(id))?;
    if chat["type"] != "private" || chat["id"] != id || from["is_bot"] == true {
        return None;
    }
    let text = |key: &str| from[key].as_str().filter(|value| !value.is_empty()).map(str::to_owned);
    Some(Sender {
        id,
        first_name: text("first_name").unwrap_or_else(|| "Telegram 用户".into()),
        last_name: text("last_name"),
        username: text("username"),
    })
}
