//! 双频道离线稳定性测试。默认跑一轮故障回放和一次磁盘重启。
//! PAPERVANE_SOAK_SECONDS=259200 时，故障回放在同一个内存库里持续运行 72 小时。

use std::{
    env, fs,
    path::PathBuf,
    process,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::{Duration, Instant},
};

use anyhow::{Context, Result, ensure};
use papervane::{
    Fut, clock,
    delivery::{Kind, MediaError, MediaStore, Settings, Task, Worker},
    demo::{CHANNEL, FakeTelegram, USER, World},
    store::Store,
    telegram::{Reason, Reply, Telegram, TelegramError, Upload},
};
use rusqlite::params;
use serde_json::{Value, json};

const HEALTHY: i64 = CHANNEL - 1;
const LOST: TelegramError = TelegramError::Unknown { status: None };

async fn setup() -> Result<World> {
    let world = World::new(true, false)?;
    world.set_up().await?;
    // 模拟选择器默认只会返回第一个频道。用第二个编号回应真实的绑定请求。
    world.say("/connect").await?;
    let request: i64 = world.store.read(|db| {
        let sql = "SELECT request_id FROM channel_binding_requests WHERE completed_at IS NULL";
        Ok(db.query_row(sql, [], |row| row.get(0))?)
    })?;
    let update = json!({"message": {
        "message_id": 600001, "chat": {"id": USER, "type": "private"},
        "from": {"id": USER, "is_bot": false, "first_name": "小林"},
        "chat_shared": {"request_id": request, "chat_id": HEALTHY}
    }});
    world.bot.handle(&update).await?;
    world.press("确认并开始转发").await?;
    Ok(world)
}

fn task(world: &World, post: &str, channel: i64) -> Result<Task> {
    world.store.read(|db| {
        let sql = "SELECT t.id FROM delivery_tasks t JOIN x_posts p ON p.id = t.post_id
                   JOIN telegram_channels c ON c.id = t.channel_id
                   WHERE p.x_post_id = ?1 AND c.telegram_chat_id = ?2";
        let id: String = db.query_row(sql, params![post, channel], |row| row.get(0))?;
        Task::load(db, &id)?.context("找不到投递任务")
    })
}

fn sent(task: &Task, attempts: i64, parts: usize) {
    assert_eq!(task.status, "sent");
    assert_eq!(task.attempt, attempts);
    assert!(task.sent && task.message_id.is_some());
    assert_eq!(task.receipts.len(), parts);
    assert!(task.receipts.iter().all(|part| part["complete"] == true));
}

struct TextOnly;

impl MediaStore for TextOnly {
    fn prepare<'a>(&'a self, _: &'a str, _: Kind) -> Fut<'a, Result<Upload, MediaError>> {
        panic!("纯文本重启测试不应该请求附件")
    }
}

#[derive(Default)]
struct ExitOnSecondPart(AtomicUsize);

impl Telegram for ExitOnSecondPart {
    fn call<'a>(&'a self, method: &'a str, params: Value, _: Vec<Upload>) -> Fut<'a, Reply> {
        assert_eq!(method, "sendMessage");
        assert_eq!(params["chat_id"], CHANNEL);
        Box::pin(async move {
            if self.0.fetch_add(1, Ordering::Relaxed) == 1 {
                // 仅子进程走到这里，跳过析构和数据库正常关闭，模拟第二段回执丢失。
                process::exit(73);
            }
            Ok(json!({"message_id": 810, "chat": {"id": CHANNEL}}))
        })
    }
}

fn disk_worker(dir: &std::path::Path, api: Arc<dyn Telegram>) -> Result<(Arc<Store>, Worker)> {
    let store = Arc::new(Store::open(&dir.join("test.db"))?);
    let settings = Settings {
        bot_username: "demo_bot".into(),
        max_attempts: 3,
        retry_base_seconds: 30,
        timeout: Duration::from_secs(5),
    };
    let worker = Worker::new(store.clone(), api, Arc::new(TextOnly), settings);
    Ok((store, worker))
}

struct Fixture(PathBuf);

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[tokio::test]
async fn 磁盘重启保留首段回执且其他频道照常发送() -> Result<()> {
    const CHILD: &str = "PAPERVANE_TEST_CRASH_TASK";
    if let Ok(id) = env::var(CHILD) {
        let dir = env::current_dir()?;
        ensure!(dir.ends_with(format!("papervane-restart-{}", uuid::Uuid::parse_str(&id)?)));
        ensure!(dir.join("test.db").is_file());
        let (_, worker) = disk_worker(&dir, Arc::new(ExitOnSecondPart::default()))?;
        worker.attempt(&id).await;
        anyhow::bail!("没有到达第二次模拟发送")
    }

    let world = setup().await?;
    let post = world.publish(&"x".repeat(5000), 0);
    assert_eq!(world.collector.run_once().await?, 2);
    let failed = task(&world, &post, CHANNEL)?.id;
    let healthy = task(&world, &post, HEALTHY)?.id;
    let dir = env::temp_dir().join(format!("papervane-restart-{failed}"));
    fs::create_dir(&dir)?;
    let dir = Fixture(dir);
    world.store.read(|db| {
        db.execute("VACUUM INTO ?1", [dir.0.join("test.db").to_str().context("临时目录需为 UTF-8")?])?;
        Ok(())
    })?;
    let child = process::Command::new(env::current_exe()?)
        .args(["--exact", "磁盘重启保留首段回执且其他频道照常发送"])
        .env(CHILD, &failed)
        .current_dir(&dir.0)
        .output()?;
    assert_eq!(child.status.code(), Some(73), "{child:?}");
    let api = Arc::new(FakeTelegram::default());
    {
        let (store, worker) = disk_worker(&dir.0, api.clone())?;
        assert_eq!(worker.recover()?, 1);
        assert_eq!(worker.due(10)?, std::slice::from_ref(&healthy));
        worker.run_due(10).await?;
        let delivered = store.read(|db| Task::load(db, &healthy)?.context("缺少正常频道任务"))?;
        sent(&delivered, 1, 2);
    }
    let (store, worker) = disk_worker(&dir.0, api.clone())?;
    assert_eq!(worker.recover()?, 0);
    worker.attempt(&failed).await;
    worker.attempt(&healthy).await;
    let partial = store.read(|db| Task::load(db, &failed)?.context("缺少中断任务"))?;
    assert_eq!(partial.status, "uncertain");
    assert_eq!(partial.attempt, 1);
    assert_eq!(partial.receipts.len(), 1);
    assert_eq!(partial.receipts[0]["message_ids"][0], 810);
    assert_eq!(api.calls().len(), 2);
    assert!(api.calls().iter().all(|call| call.params["chat_id"] == HEALTHY));
    Ok(())
}

async fn forward(world: &World, text: &str, parts: usize) -> Result<Task> {
    let post = world.publish(text, 0);
    assert_eq!(world.collector.run_once().await?, 2);
    world.worker.run_due(2).await?;
    // 同一轮内就要送达，不能等故障频道重新可用才补发。
    sent(&task(world, &post, HEALTHY)?, 1, parts);
    task(world, &post, CHANNEL)
}

async fn interrupt(world: &World) -> Result<Task> {
    let post = world.publish("投递中断", 0);
    assert_eq!(world.collector.run_once().await?, 2);
    let pending = task(world, &post, CHANNEL)?;
    world.slow_down(Duration::from_secs(1));
    {
        // 真正领取后在等待假接口响应时取消，再走启动时的恢复路径。没有退出进程。
        let attempt = std::pin::pin!(world.worker.attempt(&pending.id));
        let mut context = std::task::Context::from_waker(std::task::Waker::noop());
        assert!(attempt.poll(&mut context).is_pending());
        assert_eq!(task(world, &post, CHANNEL)?.status, "processing");
    }
    world.slow_down(Duration::ZERO);
    assert_eq!(world.worker.recover()?, 1);
    assert_eq!(world.worker.recover()?, 0);
    world.worker.run_due(2).await?;
    sent(&task(world, &post, HEALTHY)?, 1, 1);
    let recovered = task(world, &post, CHANNEL)?;
    assert_eq!(recovered.status, "uncertain");
    assert_eq!(recovered.error.as_deref(), Some("worker_reclaimed_processing_task"));
    Ok(recovered)
}

fn position(world: &World) -> Result<Option<String>> {
    world.store.read(|db| {
        Ok(db.query_row("SELECT last_seen_post_id FROM workspace_x_sources", [], |row| row.get(0))?)
    })
}

async fn round(world: &World) -> Result<(usize, usize)> {
    // 先让模拟来源报告缺页，最后补齐。同一批帖子会再次经过采集、入库和去重。
    let cursor = position(world)?;
    let before = world.count("sendMessage");
    world.fail_source(None, true);
    let ok = forward(world, "正常", 1).await?;
    sent(&ok, 1, 1);

    world.script([Some(TelegramError::NotSent)]);
    let offline = forward(world, "发送前断网", 1).await?;
    assert_eq!(offline.status, "queued");
    assert_eq!(offline.error.as_deref(), Some("telegram_unreachable"));
    assert!(offline.next_attempt_at.is_some_and(|at| at > clock::now()));

    world.script([Some(LOST)]);
    let unknown = forward(world, "回执丢失", 1).await?;
    assert_eq!(unknown.status, "uncertain");
    assert!(!unknown.has_evidence());
    world.script([None, Some(LOST)]);
    let partial = forward(world, &"x".repeat(5000), 2).await?;
    assert_eq!(partial.status, "uncertain");
    assert_eq!(partial.receipts.len(), 1);
    assert_eq!(partial.receipts[0]["message_ids"][0].as_i64(), Some(partial.message_id.unwrap()));

    let interrupted = interrupt(world).await?;
    world.script([Some(TelegramError::Rejected {
        code: 429,
        reason: Reason::Other,
        retry_after: Some(120),
    })]);
    let limited = forward(world, "触发限流", 1).await?;
    let held = forward(world, "限流期间到达", 1).await?;
    assert_eq!((limited.attempt, held.attempt), (1, 0));
    for waiting in [&limited, &held] {
        assert_eq!(waiting.status, "queued");
        assert_eq!(waiting.error.as_deref(), Some("telegram_429"));
        assert_eq!(waiting.next_attempt_at, waiting.channel_retry_at);
        assert!(waiting.next_attempt_at.is_some_and(|at| at > clock::now()));
    }
    assert!(world.worker.due(1)?.is_empty());

    // 仅在测试库中让退避到期，测试总时长始终由真实单调时钟计量。
    world.store.write(|db| {
        let clear = "UPDATE telegram_channels SET publish_retry_at = NULL WHERE id = ?1";
        assert_eq!(db.execute(clear, [&limited.channel_id])?, 1);
        let due =
            "UPDATE delivery_tasks SET next_attempt_at = NULL WHERE channel_id = ?1 AND status = 'queued'";
        assert_eq!(db.execute(due, [&limited.channel_id])?, 3);
        Ok(())
    })?;
    world.worker.run_due(3).await?;
    for previous in [&offline, &limited, &held] {
        sent(&task(world, &previous.post_x_id, CHANNEL)?, previous.attempt + 1, 1);
    }

    let calls = world.count("sendMessage");
    // 正常、断网重试、丢回执、长文、中断（A 未等到响应）、限流和新帖。
    assert_eq!(calls - before, 2 + 3 + 2 + 4 + 1 + 5);
    assert_eq!(position(world)?, cursor);
    world.fail_source(None, false);
    assert_eq!(world.collector.run_once().await?, 0);
    assert_eq!(position(world)?.as_ref(), Some(&held.post_x_id));
    let posts = [&ok, &offline, &unknown, &partial, &interrupted, &limited, &held];
    for post in posts {
        for channel in [CHANNEL, HEALTHY] {
            let previous = task(world, &post.post_x_id, channel)?;
            if channel == CHANNEL && post.status == "uncertain" {
                assert_eq!(previous.status, "uncertain");
                assert_eq!(previous.attempt, 1);
                assert_eq!(previous.receipts, post.receipts);
            } else {
                assert_eq!(previous.status, "sent");
            }
            world.worker.attempt(&previous.id).await;
            let current = task(world, &post.post_x_id, channel)?;
            assert_eq!(current.status, previous.status);
            assert_eq!(current.attempt, previous.attempt);
            assert_eq!(current.receipts, previous.receipts);
        }
    }
    assert!(world.worker.due(1)?.is_empty());
    let added = world.count("sendMessage") - calls;
    assert_eq!(added, 0, "回放发生重复发送");
    Ok((posts.len(), added))
}

#[tokio::test]
async fn 双频道离线连续回归() -> Result<()> {
    let target = match std::env::var("PAPERVANE_SOAK_SECONDS") {
        Err(std::env::VarError::NotPresent) => Duration::ZERO,
        seconds => {
            let n = seconds?.parse::<u64>().context("PAPERVANE_SOAK_SECONDS 应填写整数秒数")?;
            ensure!((1..=259200).contains(&n), "PAPERVANE_SOAK_SECONDS 应在 1 到 259200 之间");
            Duration::from_secs(n)
        }
    };
    let world = setup().await?;
    let baseline = world.count("sendMessage");
    let start = Instant::now();
    let mut report = start;
    let mut rounds = 0;
    let mut posts = 0;
    let mut replay_added = 0;
    // 短测也跑多轮，长测每分钟检查一轮，避免长时间占满 CPU。
    let interval = (target / 10).min(Duration::from_secs(60));
    loop {
        let tick = Instant::now();
        let (count, added) = round(&world).await?;
        posts += count;
        replay_added += added;
        rounds += 1;
        let elapsed = start.elapsed();
        let complete = elapsed >= target;
        if rounds == 1 || report.elapsed() >= Duration::from_secs(60) || complete {
            let calls = world.count("sendMessage") - baseline;
            eprintln!(
                "target_s={} elapsed_s={:.3} rounds={rounds} tasks={} healthy_sent={posts} calls={calls} \
                 replayed={} replay_added={replay_added} complete={}",
                target.as_secs(),
                elapsed.as_secs_f64(),
                posts * 2,
                posts * 2,
                u8::from(complete)
            );
            report = Instant::now();
        }
        if complete {
            return Ok(());
        }
        let wait = interval.saturating_sub(tick.elapsed()).min(target.saturating_sub(elapsed));
        tokio::time::sleep(wait).await;
    }
}
