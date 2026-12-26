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
use gate::{Feedback, Limiter, Pace, Reminders};
use ui::{Action, Page};

const SERVICE: &str = "telegram-bot";
const VIEW_TTL: Duration = Duration::from_secs(600);
const MAX_VIEWS: usize = 2048;
const CHECK_JOINED: &str = "membership.check";
const STALE: &str = "这页已失效，请点下方「主菜单」重新打开。";
const TOO_FAST: &str = "操作太快了，请等 10 秒再试。";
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
    health: Option<Arc<crate::source::chain::SourceChain>>,
    poll_seconds: u64,
    translation_enabled: bool,
    trial_worker: Option<Arc<crate::delivery::Worker>>,
    join_gate: Option<JoinGate>,
    views: Mutex<HashMap<i64, View>>,
    limiter: Mutex<Limiter>,
    navigation: Mutex<Feedback>,
    feedback: Mutex<Feedback>,
    reminders: Mutex<Reminders>,
    pending_join: Mutex<HashMap<i64, (i64, Instant)>>,
    retry_at: Mutex<HashMap<i64, Instant>>,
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
        Self {
            store,
            telegram,
            source,
            me,
            join_gate,
            health: None,
            poll_seconds: 60,
            translation_enabled: false,
            trial_worker: None,
            views: Mutex::default(),
            limiter: Mutex::default(),
            navigation: Mutex::default(),
            feedback: Mutex::default(),
            reminders: Mutex::default(),
            pending_join: Mutex::default(),
            retry_at: Mutex::default(),
        }
    }

    pub fn with_health(mut self, chain: Arc<crate::source::chain::SourceChain>, interval: Duration) -> Self {
        self.health = Some(chain);
        self.poll_seconds = interval.as_secs();
        self
    }

    pub fn with_translation(mut self, enabled: bool) -> Self {
        self.translation_enabled = enabled;
        self
    }

    pub fn with_trial_worker(mut self, worker: Arc<crate::delivery::Worker>) -> Self {
        self.trial_worker = Some(worker);
        self
    }

    fn views(&self) -> MutexGuard<'_, HashMap<i64, View>> {
        self.views.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// 取一批更新并逐条处理。每条处理完就记下进度，重启不会重复执行。
    pub async fn poll(&self) -> Result<(), TelegramError> {
        let lost = |_| TelegramError::Unknown { status: None };
        let mut offset: i64 = self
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
            let Some(id) = update["update_id"].as_i64().filter(|id| *id >= offset && *id < i64::MAX) else {
                continue;
            };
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
            offset = id + 1;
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
        // 连按同一页时，只有第一个有效动作消耗业务额度。旧按钮只做有上限的应答，
        // 不访问数据库或发起来源请求，不能挤掉真正的下一步操作。
        let (stale, navigation) = {
            let views = self.views();
            let live = views.get(&sender.id).filter(|v| v.expires > Instant::now());
            if is_callback {
                let data = callback["data"].as_str().unwrap_or_default();
                let action =
                    live.filter(|v| message["message_id"] == v.message_id).and_then(|v| v.choices.get(data));
                let read_only = matches!(
                    action,
                    Some(
                        Action::Home
                            | Action::Help
                            | Action::Settings
                            | Action::Records { .. }
                            | Action::Status
                    )
                );
                let valid_join = data == CHECK_JOINED
                    && self
                        .pending_join
                        .lock()
                        .unwrap_or_else(PoisonError::into_inner)
                        .get(&sender.id)
                        .is_some_and(|(mid, expires)| {
                            message["message_id"] == *mid && *expires > Instant::now()
                        });
                (action.is_none() && !valid_join, read_only)
            } else {
                // 已验证用户达到业务限额后，仍应能查看是否发出或需要核对。
                let read_only = !message["chat_shared"].is_object()
                    && matches!(
                        message["text"].as_str(),
                        Some(
                            "/start"
                                | "/menu"
                                | "/cancel"
                                | "/help"
                                | "🏠 主菜单"
                                | "返回首页"
                                | "/records"
                                | "/status"
                                | "📊 日志"
                                | "🩺 状态"
                        )
                    );
                (false, live.is_some() && read_only)
            }
        };
        if stale {
            return self.limited_answer(sender.id, callback, STALE).await;
        }
        let pace = if navigation {
            self.navigation.lock().unwrap_or_else(PoisonError::into_inner).check(
                sender.id,
                Duration::from_millis(667),
                15,
            )
        } else {
            self.limiter.lock().unwrap_or_else(PoisonError::into_inner).check(sender.id)
        };
        match pace {
            Pace::Normal => {}
            _ if is_callback => return self.limited_answer(sender.id, callback, TOO_FAST).await,
            Pace::Drop if !navigation && !self.views().contains_key(&sender.id) => return Ok(()),
            Pace::Warn | Pace::Drop => {
                let reply = self
                    .reminders
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .allow(sender.id, message["text"].as_str());
                return if reply { self.notice(sender.id, TOO_FAST).await } else { Ok(()) };
            }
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
        if callback.is_object() {
            let Some(id) = callback["id"].as_str() else { return Ok(false) };
            let fresh = {
                let mut pending = self.pending_join.lock().unwrap_or_else(PoisonError::into_inner);
                let matched = callback["data"] == CHECK_JOINED
                    && pending.get(&sender.id).is_some_and(|(mid, expires)| {
                        callback["message"]["message_id"] == *mid && *expires > Instant::now()
                    });
                if matched {
                    pending.remove(&sender.id);
                }
                matched
            };
            if !fresh {
                self.answer(id, STALE).await?;
                return Ok(false);
            }
            self.answer(id, "正在核验…").await?;
        } else {
            self.pending_join.lock().unwrap_or_else(PoisonError::into_inner).remove(&sender.id);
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
        let sent =
            self.send(sender.id, json!({"text": text, "reply_markup": {"inline_keyboard": rows}})).await?;
        if let Some(mid) = private_receipt(&sent, sender.id) {
            let mut pending = self.pending_join.lock().unwrap_or_else(PoisonError::into_inner);
            if pending.len() >= MAX_VIEWS {
                pending.retain(|_, (_, expires)| *expires > Instant::now());
            }
            if pending.len() < MAX_VIEWS {
                pending.insert(sender.id, (mid, Instant::now() + VIEW_TTL));
            }
        }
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
            // 输入框必须是本人刚刚打开的兑换页。先消费提示再等待 Telegram 删除消息。
            let redeem = self.views().get_mut(&sender.id).is_some_and(|view| {
                view.choices.clear();
                matches!(view.prompt.take(), Some(Action::Keys(pages::keys::KeyAction::RedeemInput)))
                    && view.expires > Instant::now()
                    && !forwarded(message)
                    && text.starts_with("pvadmin_")
            });
            let target = json!({"chat_id": sender.id, "message_id": message["message_id"]});
            let removed = matches!(
                self.telegram.call("deleteMessage", target, Vec::new()).await,
                Ok(Value::Bool(true))
            );
            if redeem {
                if !removed {
                    self.notice(sender.id, "未能自动删除授权码，请手动删除这条输入。").await?;
                }
                return self
                    .run(sender, Action::Keys(pages::keys::KeyAction::RedeemInput), Some(text), None)
                    .await;
            }
            self.views().remove(&sender.id);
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
            // 铺键盘与打开首页是两条不同消息。前者失去回执时不重发它，也不让它卡住首页。
            let body = json!({"text": "常用功能在输入框下方。", "reply_markup": keyboard()});
            match self.private_call("sendMessage", sender.id, body).await {
                Ok(_) => {}
                Err(TelegramError::Rejected { code: 429, retry_after: Some(s @ 1..=2), .. }) => {
                    tokio::time::sleep(Duration::from_secs(s as u64)).await;
                }
                Err(TelegramError::Rejected { code: 403 | 429, .. }) => return Ok(()),
                Err(_) => log::warn!("底部键盘未确认送达，继续打开请求的菜单"),
            }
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
            let mut space = spaces.iter().find(|space| Some(&space.id) == wanted.as_ref());
            if space.is_none() {
                // 原空间权限变了，旧按钮或输入不能自动落到另一个可用空间。
                if wanted.is_some() && !matches!(action, Action::Home) {
                    return refuse("原空间的访问权限已变化，操作已取消。请重新打开主菜单。");
                }
                space = spaces.first();
            }
            let Some(space) = space.cloned() else {
                return refuse("你还没有可用的空间，请联系运营者。");
            };
            Ok(Session { user, space, spaces })
        })
    }

    async fn publish(&self, chat_id: i64, session: &Session, page: Page, edit: Option<i64>) -> Result<()> {
        let mut choices = HashMap::new();
        let mut rows = Vec::new();
        let protected = page.copy_text.is_some();
        if let Some(code) = page.copy_text {
            rows.push(json!([{"text":"📋 复制管理员私钥","copy_text":{"text":code.expose()}}]));
        }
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
        if protected {
            body["protect_content"] = true.into();
        } else if let Some(id) = edit {
            body["message_id"] = id.into();
            match self.private_call("editMessageText", chat_id, body.clone()).await {
                Ok(value) if private_receipt(&value, chat_id) == Some(id) => {
                    message_id = Some(id);
                }
                // 只在确定未编辑或原消息已不能编辑时，才尝试另发一条。
                Err(TelegramError::NotSent | TelegramError::Rejected { code: 400, .. }) => {}
                _ => anyhow::bail!("没有收到可信的菜单编辑回执"),
            }
            body.as_object_mut().expect("上面构造的是对象").remove("message_id");
        }
        let message_id = match message_id {
            Some(id) => id,
            None => {
                let sent = self.send(chat_id, body).await?;
                private_receipt(&sent, chat_id).context("没有收到可信的菜单发送回执")?
            }
        };
        let mut views = self.views();
        if views.len() >= MAX_VIEWS && !views.contains_key(&chat_id) {
            views.retain(|_, view| view.expires > Instant::now());
            if views.len() >= MAX_VIEWS
                && let Some(oldest) = views.iter().min_by_key(|(_, view)| view.expires).map(|(id, _)| *id)
            {
                views.remove(&oldest);
            }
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

    /// 同一私聊的发送和编辑共享 Telegram 给出的等待时间。长时间限流不阻塞其他用户。
    async fn private_call(&self, method: &str, chat_id: i64, mut body: Value) -> crate::telegram::Reply {
        let held = self
            .retry_at
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .get(&chat_id)
            .is_some_and(|until| *until > Instant::now());
        if held {
            return Err(TelegramError::Rejected {
                code: 429,
                reason: crate::telegram::Reason::Other,
                retry_after: None,
            });
        }
        body["chat_id"] = chat_id.into();
        let result = self.telegram.call(method, body, Vec::new()).await;
        if let Err(TelegramError::Rejected { code: 429, retry_after, .. }) = result {
            let now = Instant::now();
            let until = now + Duration::from_secs(retry_after.unwrap_or(5).clamp(1, 86_400) as u64);
            let mut chat_limits = self.retry_at.lock().unwrap_or_else(PoisonError::into_inner);
            chat_limits.retain(|_, expiry| *expiry > now);
            chat_limits.entry(chat_id).and_modify(|at| *at = (*at).max(until)).or_insert(until);
        }
        result
    }

    /// 发私聊消息。界面消息丢了用户再点一次即可，不影响频道内容。
    async fn send(&self, chat_id: i64, body: Value) -> Result<Value> {
        self.private_call("sendMessage", chat_id, body).await.map_err(|_| anyhow::anyhow!("私聊消息未送达"))
    }

    async fn notice(&self, chat_id: i64, text: &str) -> Result<()> {
        let body = json!({"text": text, "reply_markup": keyboard()});
        match self.private_call("sendMessage", chat_id, body).await {
            Ok(_) => Ok(()),
            Err(TelegramError::Rejected { code: 429, .. }) => {
                log::warn!("私聊处于限流等待期，未重复发送提示");
                Ok(())
            }
            Err(_) => anyhow::bail!("私聊提醒未送达"),
        }
    }

    async fn limited_answer(&self, user_id: i64, callback: &Value, text: &str) -> Result<()> {
        let Some(id) = callback["id"].as_str() else { return Ok(()) };
        let pace = self.feedback.lock().unwrap_or_else(PoisonError::into_inner).check(
            user_id,
            Duration::from_millis(400),
            24,
        );
        if matches!(pace, Pace::Normal) {
            self.answer(id, text).await?;
        }
        Ok(())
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

fn private_receipt(value: &Value, chat_id: i64) -> Option<i64> {
    value["message_id"].as_i64().filter(|id| *id > 0 && value["chat"]["id"] == chat_id)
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
