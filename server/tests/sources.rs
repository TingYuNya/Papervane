//! 来源回退测试：本机起假的 FxTwitter、X 官方接口和 RSS，用真的网络代码读取。

use std::{
    sync::{Arc, Mutex},
    time::Duration,
};

use axum::{
    Router,
    extract::{Request, State},
    http::StatusCode,
};
use papervane::{
    Fut,
    alerts::Alerts,
    clock,
    collector::Collector,
    config::Secret,
    demo::{USER, World},
    source::{
        Page, PostSource, Query, SourceError, XUser,
        chain::{Backend, Fault, SourceChain},
        fxtwitter::FxTwitter,
        rss::Rss,
        xapi::XApi,
    },
};
use serde_json::{Value, json};

const TOKEN: &str = "demo-bearer";

/// 三个假来源各自的答复：状态码和正文。
#[derive(Clone, Default)]
struct Replies {
    fx_timeline: (u16, Value),
    fx_profile: (u16, Value),
    api_timeline: (u16, Value),
    api_user: (u16, Value),
    rss: (u16, String),
    seen: Vec<String>,
}

type Shared = Arc<Mutex<Replies>>;

async fn answer(State(shared): State<Shared>, request: Request) -> (StatusCode, String) {
    let mut replies = shared.lock().unwrap();
    let path = request.uri().path().to_owned();
    let (status, body) = match path.as_str() {
        "/rss/little_cat" => replies.rss.clone(),
        _ if path.starts_with("/api") => {
            let authorized =
                request.headers().get("authorization").is_some_and(|v| v == "Bearer demo-bearer");
            let reply =
                if path.contains("/by/username/") { &replies.api_user } else { &replies.api_timeline };
            if authorized { (reply.0, reply.1.to_string()) } else { (401, "{}".into()) }
        }
        _ if path.ends_with("/statuses") => (replies.fx_timeline.0, replies.fx_timeline.1.to_string()),
        _ => (replies.fx_profile.0, replies.fx_profile.1.to_string()),
    };
    replies.seen.push(path);
    (StatusCode::from_u16(status).unwrap(), body)
}

struct Lab {
    world: World,
    replies: Shared,
    chain: Arc<SourceChain>,
    collector: Collector,
}

fn missing() -> (u16, Value) {
    (404, json!({"code": 404, "results": [], "cursor": {"top": null, "bottom": null}}))
}

fn profile() -> (u16, Value) {
    (200, json!({"code": 200, "user": {"id": "7001", "screen_name": "little_cat", "name": "小猫日记"}}))
}

fn fx_post(id: &str, text: &str) -> Value {
    json!({"id": id, "text": text, "created_timestamp": clock::now().timestamp(),
           "author": {"id": "7001", "screen_name": "little_cat"}})
}

fn fx_page(posts: &[Value]) -> (u16, Value) {
    (200, json!({"code": 200, "results": posts}))
}

fn api_post(id: &str, text: &str) -> Value {
    json!({"id": id, "text": text, "created_at": clock::iso(clock::now())})
}

fn api_page(posts: &[Value]) -> (u16, Value) {
    (200, json!({"data": posts, "meta": {"result_count": posts.len()}}))
}

fn rss_page(items: &[(&str, &str, &str)]) -> (u16, String) {
    let date = clock::now().to_rfc2822();
    let items: String = items
        .iter()
        .map(|(author, id, title)| {
            format!(
                "<item><title>{title}</title><pubDate>{date}</pubDate>
                 <link>https://x.com/{author}/status/{id}</link></item>"
            )
        })
        .collect();
    (200, format!("<rss><channel><title>小猫日记 / @little_cat</title>{items}</channel></rss>"))
}

/// `api`、`rss` 决定配了哪些备用来源。
async fn lab(api: Option<&str>, rss: bool) -> Lab {
    papervane::install_tls();
    let world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    let replies = Shared::default();
    replies.lock().unwrap().fx_profile = profile();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let app = Router::new().fallback(answer).with_state(replies.clone());
    tokio::spawn(async move { axum::serve(listener, app).await });

    let fx = FxTwitter::new(&format!("{base}/fx")).unwrap();
    let mut backends = vec![Backend { name: "主".into(), source: Arc::new(fx), authoritative: true }];
    if let Some(token) = api {
        let source = XApi::new(Secret::new(token), &format!("{base}/api")).unwrap();
        backends.push(Backend { name: "官方".into(), source: Arc::new(source), authoritative: true });
    }
    if rss {
        let source = Rss::new(Secret::new(format!("{base}/rss/{{username}}"))).unwrap();
        backends.push(Backend { name: "备用".into(), source: Arc::new(source), authoritative: false });
    }
    let chain = Arc::new(SourceChain::new(backends));
    let collector = Collector::new(world.store.clone(), chain.clone(), Duration::ZERO);
    Lab { world, replies, chain, collector }
}

impl Lab {
    fn set(&self, change: impl FnOnce(&mut Replies)) {
        change(&mut self.replies.lock().unwrap());
    }

    async fn round(&self) {
        self.collector.run_once().await.unwrap();
        self.world.worker.run_due(50).await.unwrap();
    }

    fn text(&self, column: &str) -> Option<String> {
        let sql = format!("SELECT {column} FROM workspace_x_sources");
        self.world.store.read(|db| Ok(db.query_row(&sql, [], |row| row.get(0))?)).unwrap()
    }

    /// 频道里收到的正文首行。
    fn sent(&self) -> Vec<String> {
        let calls = self.world.channel_calls();
        calls.iter().map(|call| call.text().lines().next().unwrap_or_default().to_owned()).collect()
    }
}

#[tokio::test]
async fn 主来源误报时官方接口接手且恢复后不重发() {
    let lab = lab(Some(TOKEN), false).await;
    lab.set(|r| {
        r.fx_timeline = missing();
        r.api_timeline = api_page(&[api_post("11", "第一条")]);
    });
    lab.round().await;
    assert_eq!(lab.sent(), ["第一条"]);
    // 官方接口读得完整，可以推进位置，也不算异常。
    assert_eq!((lab.text("last_seen_post_id").as_deref(), lab.text("collection_issue")), (Some("11"), None));

    lab.set(|r| r.fx_timeline = fx_page(&[fx_post("12", "第二条"), fx_post("11", "第一条")]));
    lab.round().await;
    lab.round().await;
    assert_eq!(lab.sent(), ["第一条", "第二条"]);
}

#[tokio::test]
async fn 备用源只送帖不推进位置恢复后补齐遗漏() {
    let lab = lab(None, true).await;
    lab.set(|r| r.fx_timeline = fx_page(&[fx_post("10", "起点")]));
    lab.round().await;
    lab.set(|r| {
        r.fx_timeline = (500, json!({"code": 500}));
        r.rss = rss_page(&[("little_cat", "12", "备用读到的")]);
    });
    lab.round().await;
    assert_eq!(lab.sent(), ["起点", "备用读到的"]);
    assert_eq!(lab.text("last_seen_post_id").as_deref(), Some("10"));
    assert_eq!(lab.text("collection_issue").as_deref(), Some("backup_source"));

    // 主来源恢复：备用源漏掉的 11 补发，12 不重发。
    let posts = [fx_post("12", "备用读到的"), fx_post("11", "漏掉的"), fx_post("10", "起点")];
    lab.set(|r| {
        r.fx_timeline = fx_page(&posts);
        r.rss = (503, String::new());
    });
    lab.round().await;
    lab.round().await;
    assert_eq!(lab.sent(), ["起点", "备用读到的", "漏掉的"]);
    assert_eq!(lab.text("last_seen_post_id").as_deref(), Some("12"));
    assert_eq!(lab.text("collection_issue"), None);
}

#[tokio::test]
async fn 已识别的空帖留待补齐且重复和无关作者不阻塞() {
    check_duplicate_order(false).await;
}

#[tokio::test]
async fn 同页先遇到空帖再遇到完整帖也能补齐() {
    check_duplicate_order(true).await;
}

async fn check_duplicate_order(empty_first: bool) {
    let lab = lab(None, false).await;
    lab.set(|r| r.fx_timeline = fx_page(&[fx_post("10", "起点")]));
    lab.round().await;
    lab.set(|r| r.fx_timeline = fx_page(&[fx_post("12", "有效"), fx_post("11", "")]));
    lab.round().await;
    assert_eq!(lab.sent(), ["起点", "有效"]);
    assert_eq!(lab.text("last_seen_post_id").as_deref(), Some("10"));
    assert_eq!(lab.text("collection_issue").as_deref(), Some("history_gap"));

    // 12 已保存，这次只有空壳。13 来自别的账号，两个都不应阻止前移。
    lab.set(|r| {
        let mut other = fx_post("13", "");
        other["author"] = json!({"id": "8", "screen_name": "other"});
        let [first, second] = if empty_first {
            [fx_post("11", ""), fx_post("11", "补齐")]
        } else {
            [fx_post("11", "补齐"), fx_post("11", "")]
        };
        r.fx_timeline = fx_page(&[other, fx_post("12", ""), first, second]);
    });
    lab.round().await;
    lab.round().await;
    assert_eq!(lab.sent(), ["起点", "有效", "补齐"]);
    assert_eq!(lab.text("last_seen_post_id").as_deref(), Some("12"));
    assert_eq!(lab.text("collection_issue"), None);
}

#[tokio::test]
async fn 同一条转帖经三个来源只发一次() {
    let lab = lab(Some(TOKEN), true).await;
    lab.set(|r| {
        r.fx_timeline = (500, json!({}));
        r.api_timeline = (503, json!({}));
        r.rss = rss_page(&[("other", "5", "RT by @little_cat: 原话")]);
    });
    lab.round().await;
    assert_eq!(lab.sent().len(), 1);

    lab.set(|r| {
        let mut post = api_post("30", "RT @other: 原话");
        post["referenced_tweets"] = json!([{"type": "retweeted", "id": "5"}]);
        r.api_timeline = api_page(&[post]);
    });
    lab.round().await;
    lab.set(|r| {
        let mut post = fx_post("5", "原话");
        post["author"] = json!({"id": "8", "screen_name": "other"});
        post["reposted_by"] = json!({"id": "7001", "screen_name": "little_cat"});
        r.fx_timeline = fx_page(&[post]);
    });
    lab.round().await;
    lab.round().await;
    assert_eq!(lab.sent().len(), 1, "{:?}", lab.sent());
}

#[tokio::test]
async fn 不配备用来源时照旧且能认出误报() {
    let lab = lab(None, false).await;
    lab.set(|r| r.fx_timeline = missing());
    lab.round().await;
    assert_eq!(lab.text("collection_issue").as_deref(), Some("source_unavailable"));
    assert!(lab.replies.lock().unwrap().seen.iter().all(|path| path.starts_with("/fx/")));
    // 资料还在，说明是误报，下一轮立即再试，不用干等。
    lab.set(|r| r.fx_timeline = fx_page(&[fx_post("11", "第一条")]));
    lab.round().await;
    assert_eq!(lab.sent(), ["第一条"]);
    assert_eq!(lab.text("collection_issue"), None);

    // 资料也查不到，才算账号不存在。网关自己的 404 不算。
    assert_eq!(lab.chain.lookup("little_cat").await.unwrap().id, "7001");
    lab.set(|r| r.fx_profile = (404, json!({"code": 404, "message": "User not found"})));
    assert_eq!(lab.chain.lookup("little_cat").await.unwrap_err(), SourceError::NotFound);
    lab.set(|r| r.fx_profile = (404, json!("网关错误")));
    assert_eq!(lab.chain.lookup("little_cat").await.unwrap_err(), SourceError::Network);
}

#[tokio::test]
async fn 官方密钥无效会被认出来() {
    let lab = lab(Some("wrong"), true).await;
    lab.set(|r| {
        r.fx_timeline = (500, json!({}));
        r.rss = rss_page(&[("little_cat", "12", "照样送达")]);
    });
    lab.round().await;
    assert_eq!(lab.sent(), ["照样送达"]);
    assert_eq!(lab.chain.faults(), [Fault::LockedOut { backend: "官方".into() }]);
}

/// 模拟的 X 套上来源链，配上告警。时间由测试推进。
async fn watched() -> (World, Collector, Alerts) {
    let world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    let source = Backend { name: "主来源".into(), source: world.source(), authoritative: true };
    let chain = Arc::new(SourceChain::new(vec![source]));
    let collector = Collector::new(world.store.clone(), chain.clone(), Duration::ZERO);
    let alerts = Alerts::new(chain, world.telegram.clone(), vec![USER]);
    (world, collector, alerts)
}

async fn minutes(count: usize, collector: &Collector, alerts: &mut Alerts) {
    for _ in 0..count {
        collector.run_once().await.unwrap();
        alerts.check(collector).await;
        tokio::time::advance(Duration::from_secs(60)).await;
    }
}

#[tokio::test(start_paused = true)]
async fn 持续故障只提醒一次恢复后再说一声() {
    let (world, collector, mut alerts) = watched().await;
    world.fail_source(Some(SourceError::Network), false);
    minutes(10, &collector, &mut alerts).await;
    assert!(world.private_messages("⚠️").is_empty(), "短时故障不该打扰人");
    minutes(120, &collector, &mut alerts).await;
    let told = world.private_messages("⚠️");
    assert_eq!(told.len(), 1, "{told:?}");
    assert!(told[0].contains("主来源 连续出错") && told[0].contains("@little_cat 暂时读不到"), "{}", told[0]);

    world.fail_source(None, false);
    minutes(10, &collector, &mut alerts).await;
    let solved = world.private_messages("✅ 已解除");
    assert_eq!(solved.len(), 1);
    assert!(solved[0].contains("@little_cat 不再异常"), "{}", solved[0]);
    minutes(60, &collector, &mut alerts).await;
    assert_eq!(world.private_messages("已解除").len(), 1);
}

#[tokio::test(start_paused = true)]
async fn 账号真没了会单独说明且越隔越久才查() {
    let (world, collector, mut alerts) = watched().await;
    world.fail_source(Some(SourceError::NotFound), false);
    minutes(60, &collector, &mut alerts).await;
    let told = world.private_messages("⚠️");
    assert_eq!(told.len(), 1);
    assert!(told[0].contains("@little_cat 查不到了") && !told[0].contains("接口故障"), "{}", told[0]);
    let issue = "SELECT collection_issue FROM workspace_x_sources";
    let issue: String = world.store.read(|db| Ok(db.query_row(issue, [], |row| row.get(0))?)).unwrap();
    assert_eq!(issue, "account_missing");
}

#[tokio::test(start_paused = true)]
async fn 取消关注后不再提醒() {
    let (world, collector, mut alerts) = watched().await;
    world.fail_source(Some(SourceError::Denied), false);
    minutes(8, &collector, &mut alerts).await;
    world.store.write(|db| Ok(db.execute("DELETE FROM workspace_x_sources", [])?)).unwrap();
    minutes(60, &collector, &mut alerts).await;
    assert!(world.private_messages("⚠️").is_empty());
}

#[tokio::test(start_paused = true)]
async fn 故障切换不能把网络错误当作账号失踪次数() {
    let (world, collector, mut alerts) = watched().await;
    world.fail_source(Some(SourceError::Network), false);
    minutes(2, &collector, &mut alerts).await;
    world.fail_source(Some(SourceError::NotFound), false);
    minutes(1, &collector, &mut alerts).await;
    let issue = "SELECT collection_issue FROM workspace_x_sources";
    let issue: String = world.store.read(|db| Ok(db.query_row(issue, [], |row| row.get(0))?)).unwrap();
    assert_eq!(issue, "source_unavailable");
    world.fail_source(None, false);
    world.publish("恢复", 0);
    tokio::time::advance(Duration::from_secs(4 * 60)).await;
    assert_eq!(collector.run_once().await.unwrap(), 1, "首次查不到账号只需等待五分钟");
}

#[tokio::test(start_paused = true)]
async fn 故障切换不能同时提示同一账号异常和解除() {
    let (world, collector, mut alerts) = watched().await;
    world.fail_source(Some(SourceError::Network), false);
    minutes(55, &collector, &mut alerts).await;
    world.fail_source(Some(SourceError::Denied), false);
    minutes(30, &collector, &mut alerts).await;
    assert_eq!(world.private_messages("@little_cat 受保护").len(), 1);
    assert!(world.private_messages("@little_cat 不再异常").is_empty());
    world.fail_source(None, false);
    minutes(65, &collector, &mut alerts).await;
    assert_eq!(world.private_messages("@little_cat 不再异常").len(), 1);
}

#[tokio::test(start_paused = true)]
async fn 故障切换取消关注后不能再为该账号提醒代读() {
    let (world, _, _) = watched().await;
    let backup = World::new(true, false).unwrap();
    let chain = Arc::new(SourceChain::new(vec![
        Backend { name: "主".into(), source: world.source(), authoritative: true },
        Backend { name: "备用".into(), source: backup.source(), authoritative: false },
    ]));
    let collector = Collector::new(world.store.clone(), chain.clone(), Duration::ZERO);
    let mut alerts = Alerts::new(chain, world.telegram.clone(), vec![USER]);
    world.fail_source(Some(SourceError::Network), false);
    minutes(1, &collector, &mut alerts).await;
    world.store.write(|db| Ok(db.execute("DELETE FROM workspace_x_sources", [])?)).unwrap();
    minutes(20, &collector, &mut alerts).await;
    assert!(world.private_messages("@little_cat 改由").is_empty());
}

#[tokio::test(start_paused = true)]
async fn 账号改名不沿用旧故障或发送虚假恢复() {
    let (world, collector, mut alerts) = watched().await;
    world.fail_source(Some(SourceError::Denied), false);
    minutes(60, &collector, &mut alerts).await;
    assert_eq!(world.private_messages("@little_cat 受保护").len(), 1);
    world.store.write(|db| Ok(db.execute("UPDATE x_sources SET username='new_cat'", [])?)).unwrap();
    world.fail_source(None, false);
    minutes(1, &collector, &mut alerts).await;
    assert!(collector.stuck().is_empty());
    assert!(world.private_messages("@little_cat 不再异常").is_empty());
}

/// 用模拟新帖观察实际入队时间，避免只测轮询间隔的计算结果。
async fn due(world: &World, collector: &Collector, seconds: u64) {
    world.publish("新帖", 0);
    tokio::time::advance(Duration::from_secs(seconds - 1)).await;
    assert_eq!(collector.run_once().await.unwrap(), 0, "不应早于 {seconds} 秒");
    tokio::time::advance(Duration::from_secs(1)).await;
    assert_eq!(collector.run_once().await.unwrap(), 1, "应在 {seconds} 秒采集");
}

#[tokio::test(start_paused = true)]
async fn 智能轮询按账号活跃度调整并优先服从限流() {
    let (world, collector, _) = watched().await;
    let collector = collector.with_adaptive_interval(Duration::from_secs(60));
    assert_eq!(collector.tick_interval(), Duration::from_secs(30));
    collector.run_once().await.unwrap();
    due(&world, &collector, 60).await;
    due(&world, &collector, 30).await;
    for (quiet, delay) in [(300, 60), (900, 180), (3600, 300), (21600, 600)] {
        tokio::time::advance(Duration::from_secs(quiet)).await;
        collector.run_once().await.unwrap();
        due(&world, &collector, delay).await;
    }
    world.fail_source(Some(SourceError::RateLimited(Some(245))), false);
    tokio::time::advance(Duration::from_secs(30)).await;
    collector.run_once().await.unwrap();
    world.fail_source(None, false);
    due(&world, &collector, 245).await;
}

#[tokio::test(start_paused = true)]
async fn 显式间隔及付费来源不会因活跃而加速() {
    for seconds in [15, 60, 120, 900] {
        let (world, collector, _) = watched().await;
        let base = Duration::from_secs(seconds);
        let collector = collector.with_adaptive_interval_floor(base);
        assert_eq!(collector.tick_interval(), base);
        world.publish("启动", 0);
        assert_eq!(collector.run_once().await.unwrap(), 1);
        due(&world, &collector, seconds).await;
    }
}

fn add_pending(world: &World, names: &[&str]) {
    world.store.write(|db| {
        for name in names {
            db.execute("INSERT INTO x_sources (id,username,display_name,created_at,updated_at)
                        SELECT ?1,?1,?1,created_at,updated_at FROM x_sources LIMIT 1", [name])?;
            db.execute("INSERT INTO workspace_x_sources (id,workspace_id,x_source_id,status,created_at,updated_at)
                        SELECT ?1,workspace_id,?1,'enabled',created_at,updated_at FROM workspace_x_sources LIMIT 1", [name])?;
        }
        Ok(())
    }).unwrap();
}

#[tokio::test(start_paused = true)]
async fn 多个卡住的核实任务共用本轮时限并轮流获得机会() {
    #[derive(Default)]
    struct Stalled(Mutex<Vec<String>>);
    impl PostSource for Stalled {
        fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
            self.0.lock().unwrap().push(username.to_owned());
            Box::pin(std::future::pending())
        }

        fn timeline<'a>(&'a self, _: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
            Box::pin(async { Ok(Page::default()) })
        }
    }
    let world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    add_pending(&world, &["a_pending", "b_pending", "c_rss"]);
    world
        .store
        .write(|db| {
            db.execute("UPDATE x_sources SET status='active',x_user_id='rss:c_rss' WHERE id='c_rss'", [])?;
            Ok(())
        })
        .unwrap();
    let source = Arc::new(Stalled::default());
    let collector = Collector::new(world.store.clone(), source.clone(), Duration::ZERO);
    for _ in 0..3 {
        tokio::time::timeout(Duration::from_secs(151), collector.run_once())
            .await
            .expect("核实账号的等待时间不能按数量叠加")
            .unwrap();
    }
    assert_eq!(source.0.lock().unwrap().as_slice(), ["a_pending", "b_pending", "c_rss"]);
}

#[tokio::test(start_paused = true)]
async fn 上轮只剩零头的账号下轮先核实() {
    #[derive(Default)]
    struct Slow(Mutex<Vec<String>>);
    impl PostSource for Slow {
        fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
            Box::pin(async move {
                self.0.lock().unwrap().push(username.to_owned());
                if username == "slow" {
                    tokio::time::sleep(Duration::from_secs(144)).await;
                    return Err(SourceError::Network);
                }
                tokio::time::sleep(Duration::from_secs(8)).await;
                Ok(XUser {
                    id: "73".into(),
                    username: username.into(),
                    name: "末位账号".into(),
                    avatar: None,
                })
            })
        }
        fn timeline<'a>(&'a self, _: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
            Box::pin(async { Ok(Page::default()) })
        }
    }
    let world = World::new(true, false).unwrap();
    world.set_up().await.unwrap();
    add_pending(&world, &["slow", "tail"]);
    let source = Arc::new(Slow::default());
    let collector = Collector::new(world.store.clone(), source.clone(), Duration::ZERO);
    collector.run_once().await.unwrap();
    tokio::time::advance(Duration::from_secs(900)).await;
    collector.run_once().await.unwrap();
    assert_eq!(source.0.lock().unwrap().as_slice(), ["slow", "tail", "tail", "slow"]);
    let ok: bool = world
        .store
        .read(|db| {
            Ok(db.query_row(
                "SELECT status = 'active' AND x_user_id = '73' FROM x_sources WHERE id = 'tail'",
                [],
                |r| r.get(0),
            )?)
        })
        .unwrap();
    assert!(ok);
}

#[tokio::test(start_paused = true)]
async fn 数字编号补齐后不沿用旧身份不存在的退避但仍服从限流() {
    struct Upgrade(SourceError, Mutex<Vec<String>>);
    impl PostSource for Upgrade {
        fn lookup<'a>(&'a self, username: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
            Box::pin(async move {
                Ok(XUser {
                    id: "72".into(), username: username.into(), name: "已核实".into(), avatar: None
                })
            })
        }
        fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
            Box::pin(async move {
                self.1.lock().unwrap().push(query.user_id.clone());
                if query.user_id.starts_with("rss:") { Err(self.0.clone()) } else { Ok(Page::default()) }
            })
        }
    }
    for (error, expected) in [(SourceError::NotFound, 2), (SourceError::RateLimited(Some(300)), 1)] {
        let world = World::new(true, false).unwrap();
        world.set_up().await.unwrap();
        world
            .store
            .write(|db| Ok(db.execute_batch("UPDATE x_sources SET x_user_id='rss:little_cat'")?))
            .unwrap();
        let source = Arc::new(Upgrade(error, Mutex::default()));
        let collector = Collector::new(world.store.clone(), source.clone(), Duration::ZERO)
            .with_adaptive_interval(Duration::from_secs(60));
        collector.run_once().await.unwrap();
        tokio::time::advance(Duration::from_secs(30)).await;
        collector.run_once().await.unwrap();
        let seen = source.1.lock().unwrap();
        assert_eq!(seen.len(), expected);
        if expected == 2 {
            assert_eq!(seen[1], "72");
        }
    }
}

#[tokio::test(start_paused = true)]
async fn 同号两条规则只读一遍且错峰不耽误续页() {
    use tokio::time::Instant;

    #[derive(Default)]
    struct Pages(Mutex<Vec<(String, Instant)>>);
    impl PostSource for Pages {
        fn lookup<'a>(&'a self, _: &'a str) -> Fut<'a, Result<XUser, SourceError>> {
            unreachable!("两个账号均已核实")
        }

        fn timeline<'a>(&'a self, query: &'a Query) -> Fut<'a, Result<Page, SourceError>> {
            Box::pin(async move {
                let page = query.cursor.as_deref().unwrap_or("1").parse::<u32>().unwrap();
                let name = &query.username;
                self.0.lock().unwrap().push((format!("{name}/{page}"), Instant::now()));
                let next = (name == "little_cat" && page < 4).then(|| (page + 1).to_string());
                Ok(Page { next, ..Default::default() })
            })
        }
    }

    let (world, _, _) = watched().await;
    world.say("/sources").await.unwrap();
    world.press("添加 X 账号").await.unwrap();
    world.say("@small_bear").await.unwrap();
    world.press("确认添加").await.unwrap();
    world.press("确认并开始转发").await.unwrap();
    // 加一个频道，也订阅小猫。验证同一账号跨规则共用一套采集进度。
    world
        .store
        .write(|db| {
            db.execute_batch(
                "INSERT INTO telegram_channels
                (id,workspace_id,telegram_chat_id,title,bot_can_post,status,created_at,updated_at)
             SELECT 'other',workspace_id,-9001,'备用',1,'active',created_at,updated_at FROM telegram_channels;
             INSERT INTO subscriptions (id,workspace_id,channel_id,x_source_id,status,created_at,updated_at)
             SELECT 'cat2',workspace_id,'other',x_source_id,'active',created_at,updated_at FROM subscriptions
             WHERE x_source_id=(SELECT id FROM x_sources WHERE username='little_cat')",
            )?;
            Ok(())
        })
        .unwrap();
    let source = Arc::new(Pages::default());
    let gap = Duration::from_secs(2);
    let collector = Collector::new(world.store.clone(), source.clone(), gap)
        .with_adaptive_interval(Duration::from_secs(60));
    collector.run_once().await.unwrap();
    tokio::time::advance(Duration::from_secs(30)).await;
    collector.run_once().await.unwrap();
    let calls = source.0.lock().unwrap();
    let mut pages: Vec<_> = calls.iter().map(|(page, _)| page.as_str()).collect();
    pages.sort_unstable();
    assert_eq!(pages, ["little_cat/1", "little_cat/2", "little_cat/3", "little_cat/4", "small_bear/1"]);
    assert!(calls[3].1 - calls[0].1 >= gap);
    assert_eq!(calls[4].0, "little_cat/4");
}
