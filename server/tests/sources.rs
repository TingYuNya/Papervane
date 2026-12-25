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
    alerts::Alerts,
    clock,
    collector::Collector,
    config::Secret,
    demo::{USER, World},
    source::{
        PostSource, SourceError,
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
