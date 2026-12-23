//! 装配与运行：一个线程上同时跑采集、投递和机器人三个循环。

use std::{fs::File, sync::Arc, time::Duration};

use anyhow::{Context, Result, bail};
use serde_json::json;
use tokio::sync::watch;

use crate::{
    bot::{self, Bot, Identity},
    clock,
    collector::Collector,
    config::Config,
    delivery::{MediaCache, Settings, Worker},
    source::fxtwitter::FxTwitter,
    store::{Store, grant_owner},
    telegram::{BotApi, Telegram, TelegramError},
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

    let source = Arc::new(FxTwitter::new(&config.x_api_base)?);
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
    let worker = Worker::new(store.clone(), telegram.clone(), Arc::new(media), settings);
    worker.recover()?;
    let collector = Collector::new(store.clone(), source.clone(), config.poll_gap);
    let bot = Bot::new(store.clone(), telegram, source, me, config.join_gate);

    serve(&store, &collector, &worker, &bot, config.poll_interval, stop).await;
    log::info!("已停止");
    Ok(())
}

/// 三个循环一起跑，直到收到停机信号。采集和菜单随时可以打断，投递要等手头这条有了结果。
pub async fn serve(
    store: &Store,
    collector: &Collector,
    worker: &Worker,
    bot: &Bot,
    interval: Duration,
    stop: Stop,
) {
    let mut interrupted = stop.clone();
    let interruptible = async {
        tokio::select! {
            _ = interrupted.wait_for(|stop| *stop) => {}
            () = collect_loop(collector, interval) => {}
            () = bot_loop(bot) => {}
        }
    };
    tokio::join!(interruptible, deliver_loop(worker, store, stop));
}

/// 只检查配置和连接，不采集也不发帖。
pub async fn check(config: Config) -> Result<()> {
    let telegram = BotApi::new(config.bot_token)?;
    match bot::identify(&telegram).await {
        Ok(me) => println!("配置正确，机器人是 @{}", me.username),
        Err(error) => bail!(explain(error)),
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

async fn collect_loop(collector: &Collector, interval: Duration) {
    loop {
        if collector.run_once().await.is_err() {
            log::error!("本轮采集没有完成，请检查数据文件和磁盘空间");
        }
        tokio::time::sleep(interval).await;
    }
}

async fn bot_loop(bot: &Bot) {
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
        let due = worker.due(20).unwrap_or_else(|_| {
            log::error!("读取发送队列失败，请检查数据文件");
            Vec::new()
        });
        for id in &due {
            if *stop.borrow() {
                return;
            }
            worker.attempt(id).await;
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
