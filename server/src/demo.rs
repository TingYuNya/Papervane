//! 离线世界：假的 X、假的 Telegram，配上真的采集、投递和机器人。
//!
//! `papervane demo` 和闭环测试共用这一套，演示走的就是正式代码。

use std::{
    collections::VecDeque,
    fs::File,
    path::PathBuf,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use anyhow::{Context, Result};
use serde_json::{Value, json};
use tokio::sync::watch;

use crate::{
    Fut,
    bot::{Bot, Identity},
    clock,
    collector::Collector,
    config::{JoinGate, Secret, WebConfig},
    delivery::{MediaError, MediaStore, Settings, Worker},
    source::{Media, MediaKind, Page, PostSource, Query, RawPost, SourceError, XUser, id_number},
    store::{Pulse, Store, grant_owner, list},
    telegram::{Reply, Telegram, TelegramError, Upload},
    web::{self, Lookups, Web},
};

pub const USER: i64 = 4242;
/// 模拟用的令牌，不对应任何真实机器人。
pub const DEMO_TOKEN: &str = "1:demo";
pub const CHANNEL: i64 = -1001234567890;
const BOT: i64 = 99_999;
const AUTHOR: &str = "7001";

/// 只有 little_cat 会发帖，其他名字各得一个不同的编号。
fn author_id(username: &str) -> String {
    if username == "little_cat" {
        return AUTHOR.into();
    }
    username.bytes().fold(8000_u64, |sum, byte| sum * 7 + u64::from(byte)).to_string()
}

fn guard<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

#[derive(Clone, Debug)]
pub struct Call {
    pub method: String,
    pub params: Value,
    pub uploads: usize,
    pub failed: bool,
}

impl Call {
    /// 发出去的文字，包括附件说明。
    pub fn text(&self) -> &str {
        [&self.params["text"], &self.params["caption"], &self.params["media"][0]["caption"]]
            .into_iter()
            .find_map(Value::as_str)
            .unwrap_or_default()
    }
}

#[derive(Default)]
struct TelegramState {
    last_id: i64,
    calls: Vec<Call>,
    /// 依次用掉的频道发送结果。空表示正常送达。
    script: VecDeque<Option<TelegramError>>,
    publishers: Vec<i64>,
    /// 频道发送的耗时。
    delay: Duration,
}

#[derive(Default)]
pub struct FakeTelegram(Mutex<TelegramState>);

impl FakeTelegram {
    /// 仅供合成测试检查按钮结构。不要把消息内容打到日志。
    pub fn calls(&self) -> Vec<Call> {
        guard(&self.0).calls.clone()
    }

    fn respond(&self, method: &str, params: Value, uploads: usize) -> Reply {
        let mut state = guard(&self.0);
        let to_channel = method.starts_with("send") && params["chat_id"] == CHANNEL;
        let expected = params["media"].as_array().map_or(1, Vec::len);
        let chat_id = params["chat_id"].clone();
        let edited = params["message_id"].clone();
        let user_id = params["user_id"].clone();
        let error = if to_channel { state.script.pop_front().flatten() } else { None };
        state.calls.push(Call { method: method.into(), params, uploads, failed: error.is_some() });
        if let Some(error) = error {
            return Err(error);
        }
        Ok(match method {
            "getMe" => json!({"id": BOT, "username": "demo_bot"}),
            "editMessageText" => json!({"message_id": edited, "chat": {"id": chat_id}}),
            "getChatMember" => {
                let can_post = user_id.as_i64().is_some_and(|id| state.publishers.contains(&id));
                let status = if can_post { "administrator" } else { "member" };
                json!({"user": {"id": user_id}, "status": status, "can_post_messages": can_post})
            }
            "getChat" => {
                json!({"id": chat_id, "type": "channel", "title": "我的频道", "username": "my_channel"})
            }
            _ if method.starts_with("send") => {
                let mut message = || {
                    state.last_id += 1;
                    json!({"message_id": state.last_id, "chat": {"id": chat_id}})
                };
                if method == "sendMediaGroup" {
                    (0..expected).map(|_| message()).collect()
                } else {
                    message()
                }
            }
            _ => true.into(),
        })
    }
}

impl Telegram for FakeTelegram {
    fn call<'a>(&'a self, method: &'a str, params: Value, uploads: Vec<Upload>) -> Fut<'a, Reply> {
        Box::pin(async move {
            let wait = match method {
                "getUpdates" => Duration::from_millis(50),
                _ if params["chat_id"] == CHANNEL => guard(&self.0).delay,
                _ => Duration::ZERO,
            };
            tokio::time::sleep(wait).await;
            self.respond(method, params, uploads.len())
        })
    }
}

#[derive(Default)]
struct SourceState {
    posts: Vec<RawPost>,
    failure: Option<SourceError>,
    truncated: bool,
}

#[derive(Default)]
pub struct FakeSource(Mutex<SourceState>);

impl PostSource for FakeSource {
    fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
        Box::pin(async move {
            match guard(&self.0).failure.clone() {
                Some(error) => Err(error),
                None => Ok(XUser {
                    id: author_id(username),
                    username: username.into(),
                    name: "小猫日记".into(),
                    avatar: None,
                }),
            }
        })
    }

    fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
        Box::pin(async move {
            let state = guard(&self.0);
            if let Some(error) = state.failure.clone() {
                return Err(error);
            }
            let since = query.since_id.as_deref().and_then(id_number);
            let fresh = |post: &&RawPost| match since {
                Some(_) => id_number(&post.id) > since,
                None => query.start.is_none() || post.created_at >= query.start,
            };
            let posts = state.posts.iter().rev().filter(fresh).cloned().collect();
            Ok(Page { posts, truncated: state.truncated, ..Default::default() })
        })
    }
}

/// 不下载，拿程序自身当附件。
struct FakeMedia;

impl MediaStore for FakeMedia {
    fn prepare<'a>(&'a self, _: &'a str, _: crate::delivery::Kind) -> Fut<'a, Result<Upload, MediaError>> {
        Box::pin(async {
            let unavailable = MediaError { code: "media_cache_error", retryable: true };
            let file = std::env::current_exe().and_then(File::open).map_err(|_| unavailable)?;
            Ok(Upload {
                field: String::new(),
                file: file.into(),
                name: "a.jpg".into(),
                mime: "image/jpeg",
                size: 1,
            })
        })
    }
}

/// 一页菜单：所在消息、文字、各按钮的名字和编号。
pub type Screen = (i64, String, Vec<(String, String)>);

/// 一套可以对话、发帖、推进的模拟环境。
pub struct World {
    pub store: Arc<Store>,
    pub telegram: Arc<FakeTelegram>,
    pub bot: Bot,
    pub collector: Collector,
    pub worker: Worker,
    source: Arc<FakeSource>,
    next: Mutex<i64>,
}

impl World {
    /// `admin` 为真时用户是运营者，不受 3 条线路和 5 分钟间隔的限制。
    pub fn new(admin: bool, gate: bool) -> Result<Self> {
        let store = Arc::new(Store::in_memory()?);
        if admin {
            store.write(|db| grant_owner(db, USER))?;
        }
        let telegram = Arc::new(FakeTelegram::default());
        guard(&telegram.0).publishers = vec![USER, BOT];
        let source = Arc::new(FakeSource::default());
        let me = Identity { id: BOT, username: "demo_bot".into() };
        let gate =
            gate.then_some(JoinGate { channel_id: -1, group_id: -2, channel_url: None, group_url: None });
        let settings = Settings {
            bot_username: me.username.clone(),
            max_attempts: 3,
            retry_base_seconds: 30,
            timeout: Duration::from_secs(5),
        };
        Ok(Self {
            bot: Bot::new(store.clone(), telegram.clone(), source.clone(), me, gate),
            collector: Collector::new(store.clone(), source.clone(), Duration::ZERO),
            worker: Worker::new(store.clone(), telegram.clone(), Arc::new(FakeMedia), settings),
            store,
            telegram,
            source,
            next: Mutex::new(0),
        })
    }

    fn sequence(&self) -> i64 {
        let mut next = guard(&self.next);
        *next += 1;
        *next
    }

    fn message(&self, extra: Value) -> Value {
        let mut message = json!({
            "message_id": 500_000 + self.sequence(), "chat": {"id": USER, "type": "private"},
            "from": {"id": USER, "is_bot": false, "first_name": "小林"},
        });
        for (key, value) in extra.as_object().into_iter().flatten() {
            message[key] = value.clone();
        }
        json!({"message": message})
    }

    /// 同一份数据上的网页接口，端口由系统分配。
    pub fn web(&self, directory: Option<PathBuf>) -> Web {
        Web {
            store: self.store.clone(),
            source: self.source.clone(),
            bot_token: Secret::new(DEMO_TOKEN),
            bot_username: "demo_bot".into(),
            poll_seconds: 60,
            lookups: Lookups::default(),
            config: WebConfig {
                listen: ([127, 0, 0, 1], 0).into(),
                url: "https://demo.example/".into(),
                origin: "https://demo.example".into(),
                directory,
                session_seconds: 3600,
                login_seconds: 600,
            },
        }
    }

    pub async fn say(&self, text: &str) -> Result<()> {
        self.bot.handle(&self.message(json!({"text": text}))).await
    }

    /// 最近一页菜单：所在消息、文字、按钮。
    pub fn screen(&self) -> Option<Screen> {
        let state = guard(&self.telegram.0);
        let call =
            state.calls.iter().rfind(|call| !call.params["reply_markup"]["inline_keyboard"].is_null())?;
        let id = call.params["message_id"].as_i64().unwrap_or_else(|| {
            // 新发的消息编号等于在它之前（含它）发出的条数。
            state.last_id
        });
        let text = |value: &Value| value.as_str().unwrap_or_default().to_owned();
        let buttons = call.params["reply_markup"]["inline_keyboard"].as_array()?.iter();
        let buttons = buttons
            .flat_map(|row| row.as_array().into_iter().flatten())
            .map(|button| (text(&button["text"]), text(&button["callback_data"])))
            .collect();
        Some((id, call.text().to_owned(), buttons))
    }

    /// 点最近一页里名字含 `label` 的按钮。
    pub async fn press(&self, label: &str) -> Result<()> {
        let (id, _, buttons) = self.screen().context("还没有菜单")?;
        let (_, data) = buttons.iter().find(|(name, _)| name.contains(label)).with_context(|| {
            let names: Vec<_> = buttons.iter().map(|(name, _)| name.as_str()).collect();
            format!("找不到按钮「{label}」，现有：{}", names.join(" / "))
        })?;
        self.press_raw(id, data).await
    }

    pub async fn press_raw(&self, message_id: i64, data: &str) -> Result<()> {
        let callback = json!({
            "id": "1", "data": data, "from": {"id": USER, "is_bot": false, "first_name": "小林"},
            "message": {
                "message_id": message_id, "chat": {"id": USER, "type": "private"},
                "from": {"id": BOT, "is_bot": true},
            },
        });
        self.bot.handle(&json!({"callback_query": callback})).await
    }

    /// 在频道选择器里选中模拟频道。
    pub async fn share_channel(&self) -> Result<()> {
        let request = {
            let state = guard(&self.telegram.0);
            let picker = |call: &Call| {
                call.params["reply_markup"]["keyboard"][0][0]["request_chat"]["request_id"].as_i64()
            };
            state.calls.iter().rev().find_map(picker).context("还没有打开频道选择器")?
        };
        let shared = json!({"chat_shared": {"request_id": request, "chat_id": CHANNEL}});
        self.bot.handle(&self.message(shared)).await
    }

    /// 从零开始建好一条规则。
    pub async fn set_up(&self) -> Result<()> {
        self.say("/start").await?;
        self.press("绑定频道").await?;
        self.share_channel().await?;
        self.say("@little_cat").await?;
        self.press("确认添加").await?;
        self.press("确认并开始转发").await
    }

    /// 在模拟的 X 上发一条新帖，返回帖号。
    pub fn publish(&self, text: &str, photos: usize) -> String {
        let id = (2_000_000_000_000_000_000 + self.sequence()).to_string();
        let media = (0..photos)
            .map(|index| Media {
                key: format!("{id}_{index}"),
                kind: MediaKind::Photo,
                url: format!("https://pbs.twimg.com/media/{id}_{index}.jpg"),
                width: Some(800),
                height: Some(600),
                alt: None,
            })
            .collect();
        let post = RawPost {
            id: id.clone(),
            text: text.into(),
            created_at: Some(clock::now()),
            author: Some(AUTHOR.into()),
            media,
            ..Default::default()
        };
        guard(&self.source.0).posts.push(post);
        id
    }

    pub fn fail_source(&self, failure: Option<SourceError>, truncated: bool) {
        let mut state = guard(&self.source.0);
        (state.failure, state.truncated) = (failure, truncated);
    }

    /// 模拟的 X，供测试接到别的来源组合里。
    pub fn source(&self) -> Arc<FakeSource> {
        self.source.clone()
    }

    /// 私聊里收到的、含有指定文字的消息。
    pub fn private_messages(&self, containing: &str) -> Vec<String> {
        let state = guard(&self.telegram.0);
        let wanted = |call: &&Call| call.params["chat_id"] == USER && call.text().contains(containing);
        state.calls.iter().filter(wanted).map(|call| call.text().to_owned()).collect()
    }

    /// 安排接下来几次频道发送的结果。
    pub fn script(&self, results: impl IntoIterator<Item = Option<TelegramError>>) {
        guard(&self.telegram.0).script.extend(results);
    }

    /// 让频道发送变慢。
    pub fn slow_down(&self, delay: Duration) {
        guard(&self.telegram.0).delay = delay;
    }

    /// 改动谁有频道发布权限。
    pub fn set_publishers(&self, publishers: &[i64]) {
        guard(&self.telegram.0).publishers = publishers.to_vec();
    }

    /// 采集一轮，再把到期的任务发完。
    pub async fn advance(&self) -> Result<()> {
        self.collector.run_once().await?;
        self.worker.run_due(50).await?;
        Ok(())
    }

    /// 曾经尝试发往频道的请求，含失败的。
    pub fn channel_calls(&self) -> Vec<Call> {
        let state = guard(&self.telegram.0);
        state
            .calls
            .iter()
            .filter(|call| call.method.starts_with("send") && call.params["chat_id"] == CHANNEL)
            .cloned()
            .collect()
    }

    /// 机器人私聊里说过的最后一句话。
    pub fn last_reply(&self) -> String {
        let state = guard(&self.telegram.0);
        let private = |call: &&Call| call.params["chat_id"] == USER && !call.text().is_empty();
        state.calls.iter().rfind(private).map(|call| call.text().to_owned()).unwrap_or_default()
    }

    pub fn count(&self, method: &str) -> usize {
        guard(&self.telegram.0).calls.iter().filter(|call| call.method == method).count()
    }

    /// 每个任务的状态和原因，按创建次序。
    pub fn tasks(&self) -> Result<Vec<(String, Option<String>)>> {
        self.store.read(|db| {
            let sql = "SELECT status, last_error_code FROM delivery_tasks ORDER BY created_at, id";
            list(db, sql, [], |row| Ok((row.get(0)?, row.get(1)?)))
        })
    }
}

/// 逐步演示，并把对话打印出来。
pub async fn play() -> Result<()> {
    let world = World::new(true, false)?;
    let mut printed = 0;
    let mut show = |title: &str| {
        println!("\n━━ {title}");
        let state = guard(&world.telegram.0);
        for call in &state.calls[printed..] {
            if call.text().is_empty() {
                continue;
            }
            let place = match (call.params["chat_id"] == CHANNEL, call.failed) {
                (true, true) => "📡 发往频道时断网，不知道有没有收到",
                (true, false) => "📡 频道收到",
                _ => "🤖 机器人",
            };
            let extra = if call.uploads > 0 {
                format!("（附 {} 个附件）", call.uploads)
            } else {
                String::new()
            };
            println!("{place}{extra}\n   {}", call.text().replace('\n', "\n   "));
            for row in call.params["reply_markup"]["inline_keyboard"].as_array().into_iter().flatten() {
                let row = row.as_array().into_iter().flatten().filter_map(|button| button["text"].as_str());
                println!("   {}", row.map(|name| format!("[{name}]")).collect::<Vec<_>>().join(" "));
            }
        }
        printed = state.calls.len();
    };

    println!("离线演示：账号、频道、帖子都是假的，不联网。");
    world.say("/start").await?;
    show("你发送 /start");
    world.press("绑定频道").await?;
    show("你点「绑定频道」");
    world.share_channel().await?;
    show("你在选择器里选中「我的频道」");
    world.say("@little_cat").await?;
    show("你发送 @little_cat");
    world.press("确认添加").await?;
    show("你点「确认添加」");
    world.press("确认并开始转发").await?;
    show("你点「确认并开始转发」");

    world.publish("今天的猫在晒太阳 ☀️", 2);
    world.advance().await?;
    show("小猫日记在 X 发了一条带两张图的新帖");
    world.advance().await?;
    show("再采集一轮：同一条帖子不会重复发送");

    world.publish("这条发到一半断网了", 0);
    world.script([Some(TelegramError::Unknown { status: None })]);
    world.advance().await?;
    world.advance().await?;
    show("又发一条，但发送途中断网：只试一次，不会自动重发");
    world.say("📊 日志").await?;
    show("你点「日志」");
    world.press("待核对").await?;
    show("你点开待核对的那条");
    println!("\n演示结束，全过程走通。");
    Ok(())
}

/// 网页演示：假数据配真接口，只在本机能打开。每分钟来一条新帖，直到按 Ctrl+C。
pub async fn browse(directory: Option<PathBuf>) -> Result<()> {
    let world = World::new(true, false)?;
    world.set_up().await?;
    for (text, photos) in [("今天的猫在晒太阳 ☀️", 2), ("午睡中，请勿打扰", 0), ("新玩具到货！", 1)]
    {
        world.publish(text, photos);
        world.advance().await?;
    }
    world.script([Some(TelegramError::Unknown { status: None })]);
    world.publish("这条发到一半断网了", 0);
    world.advance().await?;

    let mut web = world.web(directory);
    web.config.listen = ([127, 0, 0, 1], 8000).into();
    web.config.origin = "http://127.0.0.1:8000".into();
    web.config.login_seconds = 86_400;
    let listener = web::listen(&web).await?;
    // 与 Telegram 打开小程序时附带登录数据的方式相同。
    let login =
        web::sign_login(DEMO_TOKEN, &json!({"id": USER, "first_name": "小林"}), clock::now().timestamp());
    let login: String = url::form_urlencoded::byte_serialize(login.as_bytes()).collect();
    println!("网页演示已开启，数据都是假的，关掉就消失。用浏览器打开：");
    println!("{}/#tgWebAppData={login}&tgWebAppVersion=9.1&tgWebAppPlatform=ios", web.config.origin);

    let (_stop, stopped) = watch::channel(false);
    tokio::spawn(web::serve(Arc::new(web), listener, stopped));
    let mut minute = tokio::time::interval(Duration::from_secs(60));
    minute.tick().await;
    loop {
        Pulse::beat(&world.store.pulse.collector);
        Pulse::beat(&world.store.pulse.worker);
        minute.tick().await;
        world.publish("又过了一分钟，猫还在睡", 0);
        world.advance().await?;
    }
}
