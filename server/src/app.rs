//! 装配与运行：一个线程上同时跑采集、投递和机器人三个循环。

use std::{fs::File, path::Path, sync::Arc, time::Duration};

use anyhow::{Context, Result, bail};
use serde_json::json;
use tokio::sync::watch;

use crate::{
    alerts::Alerts,
    bot::{self, Bot, Identity},
    clock,
    collector::Collector,
    config::Config,
    delivery::{MediaCache, Settings, Worker},
    source::{
        chain::{Backend, SourceChain},
        fxtwitter::FxTwitter,
        rss::Rss,
        xapi::{self, XApi},
    },
    store::{Pulse, Store, grant_owner},
    telegram::{BotApi, Telegram, TelegramError},
    web::{self, Lookups, Web},
};

/// 单条投递的总时限。部署脚本里的停机等待时间要比它长。
const DELIVERY_TIMEOUT: Duration = Duration::from_secs(180);
const IDLE: Duration = Duration::from_secs(30);

/// 收到停机信号后变为真。
pub type Stop = watch::Receiver<bool>;

pub async fn run(config: Config) -> Result<()> {
    let _lock = lock(&config)?;
    let store = Arc::new(Store::open(&config.data_dir.join("papervane.sqlite3"))?);
    store.write(|db| grant_owner(db, config.owner_id))?;

    let (sender, mut stop) = watch::channel(false);
    tokio::spawn(async move {
        shutdown_signal().await;
        log::info!("正在停止，等当前这条发完");
        let _ = sender.send(true);
    });

    let telegram: Arc<dyn Telegram> = Arc::new(BotApi::new(config.bot_token.clone())?);
    let Some(me) = connect(telegram.as_ref(), &mut stop).await? else { return Ok(()) };
    log::info!("已连接机器人 @{}", me.username);

    let source = Arc::new(sources(&config)?);
    log::info!("读取 X 的来源：{}", source.names().join(" → "));
    let alerts = Alerts::new(source.clone(), telegram.clone(), config.alert_recipients.clone());
    let media = MediaCache::new(
        config.data_dir.join("media"),
        config.cache_ttl,
        config.cache_max_bytes,
        config.download_timeout,
    )?;
    let settings = Settings {
        bot_username: me.username.clone(),
        max_attempts: config.max_attempts,
        retry_base_seconds: config.retry_base_seconds,
        timeout: DELIVERY_TIMEOUT,
    };
    let translator = config.translate_url.map(crate::translation::Translator::new).transpose()?;
    let translation_enabled = translator.is_some();
    let worker = Arc::new(
        Worker::new(store.clone(), telegram.clone(), Arc::new(media), settings)
            .with_content_services(translator, config.capture),
    );
    worker.recover()?;
    let collector = Collector::new(store.clone(), source.clone(), config.poll_gap);
    let collector = if config.poll_floor {
        collector.with_adaptive_interval_floor(config.poll_interval)
    } else {
        collector.with_adaptive_interval(config.poll_interval)
    };
    let web = config.web.map(|web| {
        Arc::new(Web {
            store: store.clone(),
            source: source.clone(),
            bot_token: config.bot_token.clone(),
            bot_username: me.username.clone(),
            lookups: Lookups::default(),
            poll_seconds: config.poll_interval.as_secs() as i64,
            config: web,
        })
    });
    set_menu(telegram.as_ref(), web.as_deref()).await;
    let bot_id = me.id;
    let bot = Bot::new(store.clone(), telegram.clone(), source.clone(), me, config.join_gate)
        .with_trial_worker(worker.clone())
        .with_health(source, config.poll_interval)
        .with_translation(translation_enabled);
    let web = match web {
        Some(web) => {
            let listener = web::listen(&web).await?;
            log::info!("网页已开启，本机端口 {}", web.config.listen.port());
            Some(tokio::spawn(web::serve(web, listener, stop.clone())))
        }
        None => {
            log::info!("网页未开启，请在机器人私聊里管理");
            None
        }
    };

    let alerts = (!config.alert_recipients.is_empty()).then_some(alerts);
    tokio::join!(
        crate::patrol::run(store.clone(), telegram, bot_id, stop.clone()),
        serve(&store, &collector, &worker, &bot, alerts, collector.tick_interval(), stop)
    );
    if let Some(web) = web {
        // 浏览器可能一直占着连接，最多等 5 秒。
        let _ = tokio::time::timeout(Duration::from_secs(5), web).await;
    }
    log::info!("已停止");
    Ok(())
}

/// 按次序排好来源：免费的 FxTwitter 在前，其余填了才有。
fn sources(config: &Config) -> Result<SourceChain> {
    let mut backends = vec![Backend {
        name: "FxTwitter".into(),
        source: Arc::new(FxTwitter::new(&config.x_api_base)?),
        authoritative: true,
    }];
    if let Some(token) = &config.x_api_token {
        backends.push(Backend {
            name: "X 官方接口（按量计费）".into(),
            source: Arc::new(XApi::new(token.clone(), xapi::BASE)?),
            authoritative: true,
        });
    }
    for (index, feed) in config.x_feeds.iter().enumerate() {
        backends.push(Backend {
            name: format!("备用 RSS {}", index + 1),
            source: Arc::new(Rss::new(feed.clone())?),
            authoritative: false,
        });
    }
    Ok(SourceChain::new(backends))
}

/// 聊天框左下角的按钮：开了网页就打开网页，否则列出命令。
async fn set_menu(telegram: &dyn Telegram, web: Option<&Web>) {
    let button = match web.filter(|web| web.config.url.starts_with("https:")) {
        Some(web) => json!({"type": "web_app", "text": "打开", "web_app": {"url": web.config.url}}),
        None => json!({"type": "commands"}),
    };
    let _ = telegram.call("setChatMenuButton", json!({"menu_button": button}), Vec::new()).await;
}

/// 三个循环一起跑，直到收到停机信号。采集和菜单随时可以打断，投递要等手头这条有了结果。
pub async fn serve(
    store: &Store,
    collector: &Collector,
    worker: &Worker,
    bot: &Bot,
    alerts: Option<Alerts>,
    interval: Duration,
    stop: Stop,
) {
    let mut interrupted = stop.clone();
    let interruptible = async {
        tokio::select! {
            _ = interrupted.wait_for(|stop| *stop) => {}
            () = collect_loop(collector, store, alerts, interval) => {}
            () = bot_loop(bot) => {}
        }
    };
    tokio::join!(interruptible, deliver_loop(worker, store, stop));
    worker.drain_trials().await;
}

/// 只检查配置和连接，不采集也不发帖。
pub async fn check(config: Config) -> Result<()> {
    let sources = sources(&config)?;
    let telegram = BotApi::new(config.bot_token)?;
    match bot::identify(&telegram).await {
        Ok(me) => {
            println!("配置正确，机器人是 @{}", me.username);
            println!("读取 X 的来源：{}", sources.names().join(" → "));
        }
        Err(error) => bail!(explain(error)),
    }
    Ok(())
}

/// 搬入旧版数据。要在服务停着的时候做。
pub fn import(config: &Config, old: &Path) -> Result<()> {
    let _lock = lock(config)?;
    let moved = Store::open(&config.data_dir.join("papervane.sqlite3"))?.import(old)?;
    println!(
        "搬好了：{} 条规则，{} 个账号，{} 个频道，{} 条记录。",
        moved.rules, moved.sources, moved.channels, moved.deliveries
    );
    if moved.unsettled > 0 {
        println!("有 {} 条当时正在发送，启动后会列为待核对，请到频道里看一眼。", moved.unsettled);
    }
    Ok(())
}

/// 同一数据目录只允许一个进程，否则可能重复发帖。
fn lock(config: &Config) -> Result<File> {
    std::fs::create_dir_all(&config.data_dir).context("无法创建数据目录")?;
    let file = File::create(config.data_dir.join("papervane.lock")).context("无法写入数据目录")?;
    if file.try_lock().is_err() {
        bail!("已有一个程序在使用这个数据目录，请先停掉它");
    }
    Ok(file)
}

fn explain(error: TelegramError) -> &'static str {
    match error {
        TelegramError::Rejected { code: 401 | 404, .. } => "机器人令牌无效，请从 BotFather 重新复制",
        TelegramError::NotSent => "连不上 Telegram，请检查服务器网络",
        _ => "Telegram 没有正常答复，请稍后再试",
    }
}

/// 开机时网络可能还没好，一直等到连上。令牌错误则立即退出。
async fn connect(telegram: &dyn Telegram, stop: &mut Stop) -> Result<Option<Identity>> {
    let mut wait = 2;
    loop {
        let ready = async {
            let me = bot::identify(telegram).await?;
            let webhook = telegram.call("getWebhookInfo", json!({}), Vec::new()).await?;
            Ok::<_, TelegramError>((me, webhook["url"].as_str().is_some_and(|url| !url.is_empty())))
        };
        let result = tokio::select! {
            _ = stop.wait_for(|stop| *stop) => return Ok(None),
            result = ready => result,
        };
        match result {
            Ok((_, true)) => {
                bail!("这个机器人正被别的服务以网址推送方式使用，请先在那边停用，或换一个机器人")
            }
            Ok((me, false)) => {
                let commands = json!({"commands": [
                    {"command": "start", "description": "主菜单"},
                    {"command": "rules", "description": "转发规则"},
                    {"command": "records", "description": "转发日志"},
                    {"command": "status", "description": "运行状态"},
                    {"command": "help", "description": "使用帮助"},
                ]});
                let _ = telegram.call("setMyCommands", commands, Vec::new()).await;
                return Ok(Some(me));
            }
            Err(error @ TelegramError::Rejected { code: 401 | 404, .. }) => bail!(explain(error)),
            Err(error) => log::warn!("{}，{wait} 秒后重试", explain(error)),
        }
        tokio::select! {
            _ = stop.wait_for(|stop| *stop) => return Ok(None),
            () = tokio::time::sleep(Duration::from_secs(wait)) => {}
        }
        wait = (wait * 2).min(60);
    }
}

async fn collect_loop(collector: &Collector, store: &Store, mut alerts: Option<Alerts>, interval: Duration) {
    loop {
        match collector.run_once().await {
            Ok(_) => Pulse::beat(&store.pulse.collector),
            Err(_) => log::error!("本轮采集没有完成，请检查数据文件和磁盘空间"),
        }
        if let Some(alerts) = &mut alerts {
            alerts.check(collector).await;
        }
        tokio::time::sleep(interval).await;
    }
}

/// 正式服务和本机模拟共用同一套长轮询、限流等待和断线恢复逻辑。
pub async fn bot_loop(bot: &Bot) {
    let mut wait = 1;
    loop {
        match bot.poll().await {
            Ok(()) => {
                wait = 1;
                continue;
            }
            Err(TelegramError::Rejected { code: 409, .. }) => {
                log::error!("同一个机器人正在别处运行，请停掉其中一个");
                wait = 30;
            }
            Err(TelegramError::Rejected { retry_after: Some(seconds), .. }) => wait = seconds as u64,
            Err(_) => log::warn!("暂时收不到 Telegram 消息，{wait} 秒后重试"),
        }
        tokio::time::sleep(Duration::from_secs(wait)).await;
        wait = (wait * 2).min(60);
    }
}

async fn deliver_loop(worker: &Worker, store: &Store, mut stop: Stop) {
    while !*stop.borrow() {
        Pulse::beat(&store.pulse.worker);
        let due = worker.due(20).unwrap_or_else(|_| {
            log::error!("读取发送队列失败，请检查数据文件");
            Vec::new()
        });
        for id in &due {
            if *stop.borrow() {
                return;
            }
            worker.attempt(id).await;
            // 最多 20 条一批，慢媒体可能让整批耗时超过状态页的五分钟阈值。
            Pulse::beat(&store.pulse.worker);
        }
        if !due.is_empty() {
            continue;
        }
        let next = worker.next_due().ok().flatten().and_then(|at| (at - clock::now()).to_std().ok());
        tokio::select! {
            _ = stop.wait_for(|stop| *stop) => return,
            () = store.work.notified() => {}
            () = tokio::time::sleep(next.unwrap_or(IDLE).min(IDLE)) => {}
        }
    }
}

#[cfg(unix)]
async fn shutdown_signal() {
    use tokio::signal::unix::{SignalKind, signal};
    match signal(SignalKind::terminate()) {
        Ok(mut terminate) => {
            tokio::select! {
                _ = tokio::signal::ctrl_c() => {}
                _ = terminate.recv() => {}
            }
        }
        Err(_) => _ = tokio::signal::ctrl_c().await,
    }
}

#[cfg(not(unix))]
async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::Ordering;

    #[tokio::test(start_paused = true)]
    async fn 同一批投递仍在前进时状态页不报超时() -> Result<()> {
        let world = crate::demo::World::new(true, false)?;
        world.set_up().await?;
        for title in ["第一条", "第二条"] {
            world.publish(title, 0);
        }
        assert_eq!(world.collector.run_once().await?, 2);
        world.slow_down(Duration::from_secs(1));
        let (stop, rx) = watch::channel(false);
        let watch_progress = async {
            tokio::time::sleep(Duration::from_millis(50)).await;
            // 模拟大批次开始于五分钟前。第一条发完、第二条未发完时已经有新进展。
            world.store.pulse.worker.store(clock::now().timestamp() - 301, Ordering::Relaxed);
            tokio::time::sleep(Duration::from_millis(1200)).await;
            assert_eq!(world.channel_calls().len(), 1);
            world.say("🩺 状态").await?;
            assert!(world.last_reply().contains("运行状态"));
            assert!(!world.last_reply().contains("投递　⚠️ 已超时"));
            stop.send(true)?;
            Ok::<_, anyhow::Error>(())
        };
        let ((), answer) = tokio::time::timeout(Duration::from_secs(6), async {
            tokio::join!(deliver_loop(&world.worker, &world.store, rx), watch_progress)
        })
        .await?;
        answer?;
        assert_eq!(world.channel_calls().len(), 2);
        Ok(())
    }
}
