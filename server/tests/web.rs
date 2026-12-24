//! 网页接口闭环测试：真的开端口、真的发请求，数据与机器人共用一份。

use std::{path::PathBuf, sync::Arc};

use papervane::{
    clock,
    demo::{DEMO_TOKEN, USER, World},
    install_tls,
    telegram::TelegramError,
    web,
};
use reqwest::{Method, header};
use serde_json::{Value, json};
use tokio::sync::watch;

const ORIGIN: &str = "https://demo.example";

struct Site {
    world: World,
    http: reqwest::Client,
    base: String,
    cookie: String,
    space: String,
    _stop: watch::Sender<bool>,
}

struct Reply {
    status: u16,
    body: Value,
    headers: header::HeaderMap,
}

impl Site {
    /// 建好一条规则，并以运营者身份登录网页。
    async fn open() -> Self {
        let mut site = Self::start(None).await;
        site.world.set_up().await.unwrap();
        let login = site.login(USER, "小林").await;
        site.space = login.body["current_workspace"]["id"].as_str().unwrap().to_owned();
        site
    }

    async fn start(directory: Option<PathBuf>) -> Self {
        install_tls();
        let world = World::new(true, false).unwrap();
        let web = Arc::new(world.web(directory));
        let listener = web::listen(&web).await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let (stop, stopped) = watch::channel(false);
        tokio::spawn(web::serve(web, listener, stopped));
        let http = reqwest::Client::builder().no_proxy().no_gzip().build().unwrap();
        Self { world, http, base, cookie: String::new(), space: String::new(), _stop: stop }
    }

    async fn login(&mut self, id: i64, name: &str) -> Reply {
        let user = json!({"id": id, "first_name": name});
        let data = web::sign_login(DEMO_TOKEN, &user, clock::now().timestamp());
        let reply =
            self.send(Method::POST, "/api/v1/auth/telegram/mini-app", json!({"init_data": data})).await;
        assert_eq!(reply.status, 200, "{}", reply.body);
        let cookie = reply.headers[header::SET_COOKIE].to_str().unwrap();
        assert!(cookie.contains("HttpOnly") && cookie.contains("Secure"));
        self.cookie = cookie.split(';').next().unwrap().to_owned();
        reply
    }

    async fn send(&self, method: Method, path: &str, body: Value) -> Reply {
        self.send_from(Some(ORIGIN), method, path, body).await
    }

    async fn send_from(&self, origin: Option<&str>, method: Method, path: &str, body: Value) -> Reply {
        let mut request = self.http.request(method, format!("{}{path}", self.base));
        if let Some(origin) = origin {
            request = request.header(header::ORIGIN, origin);
        }
        if !body.is_null() {
            request = request.header(header::CONTENT_TYPE, "application/json").body(body.to_string());
        }
        let response = request.header(header::COOKIE, &self.cookie).send().await.unwrap();
        let (status, headers) = (response.status().as_u16(), response.headers().clone());
        let text = response.text().await.unwrap();
        Reply { status, headers, body: serde_json::from_str(&text).unwrap_or(Value::String(text)) }
    }

    fn path(&self, path: &str) -> String {
        format!("/api/v1/workspaces/{}{path}", self.space)
    }

    async fn get(&self, path: &str) -> Value {
        let reply = self.send(Method::GET, &self.path(path), Value::Null).await;
        assert_eq!(reply.status, 200, "{path}: {}", reply.body);
        reply.body
    }

    /// 在当前空间里发一次写操作，返回状态码和内容。
    async fn act(&self, method: Method, path: &str, body: Value) -> (u16, Value) {
        let reply = self.send(method, &self.path(path), body).await;
        (reply.status, reply.body)
    }

    fn run(&self, sql: &str) {
        self.world.store.write(|db| Ok(db.execute_batch(sql)?)).unwrap();
    }

    /// 换一个角色为 `role` 的成员登录。
    async fn become_member(&mut self, role: &str) {
        self.login(77, "同事").await;
        self.run(&format!(
            "DELETE FROM workspace_members WHERE user_id = (SELECT id FROM telegram_users WHERE telegram_id = 77);
             INSERT INTO workspace_members (id, workspace_id, user_id, role, created_at)
             SELECT 'm77', '{}', id, '{role}', created_at FROM telegram_users WHERE telegram_id = 77",
            self.space
        ));
    }
}

fn id(value: &Value) -> &str {
    value["id"].as_str().unwrap()
}

#[tokio::test]
async fn 登录后才能看并且退出立即失效() {
    let mut site = Site::open().await;
    let me = site.send(Method::GET, "/api/v1/auth/me", Value::Null).await;
    assert_eq!((me.status, &me.body["user"]["account_role"]), (200, &json!("owner")));
    assert_eq!(me.headers[header::CACHE_CONTROL], "no-store");
    assert_eq!(site.send(Method::POST, "/api/v1/auth/logout", Value::Null).await.status, 204);
    let gone = site.send(Method::GET, "/api/v1/auth/me", Value::Null).await;
    assert_eq!((gone.status, &gone.body["detail"]), (401, &json!("未登录或会话已过期")));
    site.cookie.clear();
    assert_eq!(site.act(Method::GET, "/channels", Value::Null).await.0, 401);

    let forged = web::sign_login("1:other", &json!({"id": 1, "first_name": "x"}), clock::now().timestamp());
    let reply = site.send(Method::POST, "/api/v1/auth/telegram/mini-app", json!({"init_data": forged})).await;
    assert_eq!(reply.status, 401);
}

#[tokio::test]
async fn 别的网站不能借登录状态做修改() {
    let site = Site::open().await;
    let rule = site.get("/subscriptions").await[0].clone();
    let path = site.path(&format!("/subscriptions/{}", id(&rule)));
    for origin in [None, Some("https://evil.example"), Some("null")] {
        assert_eq!(site.send_from(origin, Method::DELETE, &path, Value::Null).await.status, 403);
    }
    assert_eq!(site.get("/subscriptions").await.as_array().unwrap().len(), 1);
}

#[tokio::test]
async fn 外人看不到空间成员按角色受限() {
    let mut site = Site::open().await;
    let rule = site.get("/subscriptions").await[0].clone();
    let rule_path = format!("/subscriptions/{}", id(&rule));
    site.login(77, "同事").await;
    assert_eq!(site.act(Method::GET, "/overview", Value::Null).await.0, 404);

    site.become_member("viewer").await;
    site.get("/overview").await;
    assert_eq!(site.act(Method::PATCH, &rule_path, json!({"status": "paused"})).await.0, 403);
    site.become_member("operator").await;
    assert_eq!(site.act(Method::PATCH, &rule_path, json!({"include_replies": false})).await.0, 403);
    assert_eq!(site.act(Method::DELETE, &rule_path, Value::Null).await.0, 403);
    assert_eq!(site.act(Method::POST, "/x-sources", json!({"username": "other"})).await.0, 403);
    assert_eq!(site.act(Method::PATCH, &rule_path, json!({"status": "paused"})).await.0, 200);
    assert_eq!(site.act(Method::PATCH, &rule_path, json!({"status": "active"})).await.0, 403);
    // 空间管理员也要先验证自己是频道管理员。
    site.become_member("admin").await;
    let channel = site.get("/channels").await[0].clone();
    let path = format!("/channels/{}", id(&channel));
    assert_eq!(site.act(Method::PATCH, &path, json!({"title": "改名"})).await.0, 403);
}

#[tokio::test]
async fn 账号与规则从添加到删除() {
    let site = Site::open().await;
    let (status, source) =
        site.act(Method::POST, "/x-sources", json!({"username": "https://x.com/other"})).await;
    assert_eq!((status, &source["username"]), (201, &json!("other")));
    assert_eq!(site.act(Method::POST, "/x-sources", json!({"username": "Other"})).await.0, 409);
    assert_eq!(site.act(Method::POST, "/x-sources", json!({"username": "不合法"})).await.0, 422);
    assert_eq!(site.act(Method::POST, "/x-sources", json!({"name": 1})).await.1["detail"], "请求格式无效");

    let verify = format!("/x-sources/{}/verify", id(&source));
    assert_eq!(site.act(Method::POST, &verify, Value::Null).await.0, 429);

    let channel = site.get("/channels").await[0].clone();
    let new = json!({"channel_id": id(&channel), "x_source_id": id(&source), "require_image": true});
    let (status, rule) = site.act(Method::POST, "/subscriptions", new.clone()).await;
    assert_eq!((status, &rule["status"]), (201, &json!("active")));
    assert_eq!((&rule["include_replies"], &rule["require_image"]), (&json!(false), &json!(true)));
    assert_eq!(site.act(Method::POST, "/subscriptions", new).await.0, 409);

    let path = format!("/subscriptions/{}", id(&rule));
    let seen = rule["updated_at"].as_str().unwrap();
    let versioned = format!("{path}?expected_updated_at={seen}");
    let (status, paused) = site.act(Method::PATCH, &versioned, json!({"status": "paused"})).await;
    assert_eq!((status, &paused["status"]), (200, &json!("paused")));
    // 还拿着旧页面的人不能覆盖新状态。
    assert_eq!(site.act(Method::DELETE, &versioned, Value::Null).await.0, 409);
    let none = json!({"include_originals": false, "include_quotes": false});
    assert_eq!(site.act(Method::PATCH, &path, none).await.0, 422);
    assert_eq!(site.act(Method::DELETE, &path, Value::Null).await.0, 204);
    assert_eq!(site.act(Method::GET, &path, Value::Null).await.0, 404);

    let path = format!("/x-sources/{}/unfollow", id(&source));
    assert_eq!(site.act(Method::POST, &path, json!({"confirmed": false})).await.0, 422);
    let (status, gone) = site.act(Method::POST, &path, json!({"confirmed": true})).await;
    assert_eq!((status, &gone["paused_subscriptions"]), (200, &json!(0)));
}

#[tokio::test]
async fn 停用账号会暂停规则() {
    let site = Site::open().await;
    let source = site.get("/x-sources").await[0].clone();
    let path = format!("/x-sources/{}", id(&source));
    let (_, off) = site.act(Method::PATCH, &path, json!({"enabled": false})).await;
    assert_eq!(off["workspace_status"], "disabled");
    let rule = site.get("/subscriptions").await[0].clone();
    assert_eq!(rule["status"], "paused");
    let path = format!("/subscriptions/{}", id(&rule));
    assert_eq!(site.act(Method::PATCH, &path, json!({"status": "active"})).await.0, 409);
}

#[tokio::test]
async fn 记录可翻页搜索并显示在概览() {
    let site = Site::open().await;
    for text in ["早饭", "午饭", "晚饭 Fish"] {
        site.world.publish(text, 1);
        site.world.advance().await.unwrap();
    }
    let first = site.get("/deliveries/page?limit=2").await;
    assert_eq!(first["items"][0]["post_text"], "晚饭 Fish");
    assert_eq!(first["items"][0]["media_count"], 1);
    let next = site
        .get(&format!("/deliveries/page?limit=2&cursor={}", first["next_cursor"].as_str().unwrap()))
        .await;
    assert_eq!((next["items"].as_array().unwrap().len(), &next["next_cursor"]), (1, &Value::Null));
    let found = site.get("/deliveries/page?search=fish&status=sent").await;
    assert_eq!(found["items"].as_array().unwrap().len(), 1);
    assert_eq!(site.act(Method::GET, "/deliveries/page?status=nope", Value::Null).await.0, 422);

    let overview = site.get("/overview").await;
    assert_eq!((&overview["sent_today"], &overview["delivery_counts"]["sent"]), (&json!(3), &json!(3)));
    assert_eq!(overview["services"]["worker"], "never_observed");
    let day = overview["day"].as_str().unwrap();
    let today = site.get(&format!("/deliveries/page?sent_day={day}")).await;
    assert_eq!(today["items"].as_array().unwrap().len(), 3);

    let channel = site.get("/channels").await[0].clone();
    let details = site.get(&format!("/channels/{}/details", id(&channel))).await;
    assert_eq!((&details["can_manage"], &details["active_subscription_count"]), (&json!(true), &json!(1)));
    assert_eq!(details["recent_deliveries"].as_array().unwrap().len(), 3);
}

#[tokio::test]
async fn 待核对的记录要看到最新一版才能处理() {
    let site = Site::open().await;
    site.world.script([Some(TelegramError::Unknown { status: None })]);
    site.world.publish("结果不明", 0);
    site.world.advance().await.unwrap();
    let record = site.get("/deliveries?status=uncertain").await[0].clone();
    assert_eq!((&record["can_confirm_sent"], &record["can_retry"]), (&json!(true), &json!(true)));
    let path = format!("/deliveries/{}/review", id(&record));
    let version = &record["review_version"];
    let stale = json!({"action": "confirm_sent", "expected_review_version": "0".repeat(64)});
    assert_eq!(site.act(Method::POST, &path, stale).await.0, 409);
    let unchecked = json!({"action": "retry", "expected_review_version": version});
    assert_eq!(site.act(Method::POST, &path, unchecked).await.0, 422);
    let retry =
        json!({"action": "retry", "confirm_original_not_sent": true, "expected_review_version": version});
    let (status, queued) = site.act(Method::POST, &path, retry.clone()).await;
    assert_eq!((status, &queued["status"]), (200, &json!("queued")));
    // 连点两次也只会重发一次。
    assert_eq!(site.act(Method::POST, &path, retry).await.0, 409);
    site.world.advance().await.unwrap();
    let sent = site.get(&format!("/deliveries/{}", id(&record))).await;
    assert_eq!((&sent["status"], &sent["can_retry"]), (&json!("sent"), &json!(false)));
}

#[tokio::test]
async fn 预览与实际排版一致且不会发送() {
    let site = Site::open().await;
    site.world.publish("看图", 2);
    site.world.advance().await.unwrap();
    let sent = site.world.channel_calls();
    let (rule, record) =
        (site.get("/subscriptions").await[0].clone(), site.get("/deliveries").await[0].clone());
    let mut ask = json!({
        "channel_id": rule["channel_id"], "x_source_id": rule["x_source_id"], "sample_delivery_id": id(&record),
    });
    let (status, preview) = site.act(Method::POST, "/subscriptions/preview", ask.clone()).await;
    assert_eq!((status, &preview["matched"]), (200, &json!(true)), "{preview}");
    assert_eq!(preview["messages"][0]["kind"], "album");
    assert_eq!(preview["messages"][0]["media_types"], json!(["photo", "photo"]));
    assert_eq!(preview["messages"][0]["text"], sent[0].text());
    assert_eq!(preview["messages"][0]["original_link"], true);
    ask["require_video"] = true.into();
    let (_, preview) = site.act(Method::POST, "/subscriptions/preview", ask).await;
    assert_eq!((&preview["reason"], &preview["messages"]), (&json!("video_required"), &json!([])));
    assert_eq!(site.world.channel_calls().len(), sent.len());
}

#[tokio::test]
async fn 频道与空间设置() {
    let site = Site::open().await;
    let channel = site.get("/channels").await[0].clone();
    let path = format!("/channels/{}", id(&channel));
    let edit = json!({"title": " 新名字 ", "timezone": "Asia/Tokyo", "template_layout": "text_first"});
    let (status, saved) = site.act(Method::PATCH, &path, edit).await;
    assert_eq!(
        (status, &saved["title"], &saved["template_layout"]),
        (200, &json!("新名字"), &json!("text_first"))
    );
    let (_, saved) = site.act(Method::PATCH, &path, json!({"template_layout": null})).await;
    assert_eq!((&saved["template_layout"], &saved["timezone"]), (&Value::Null, &json!("Asia/Tokyo")));
    let stranger = json!({"alert_recipient_user_ids": ["nobody"]});
    assert_eq!(site.act(Method::PATCH, &path, stranger).await.0, 422);
    assert_eq!(site.act(Method::PATCH, &path, json!({"status": "active"})).await.0, 422);

    assert_eq!(site.act(Method::PATCH, "/settings", json!({"timezone": "火星"})).await.0, 422);
    let (_, saved) = site.act(Method::PATCH, "/settings", json!({"name": "小站"})).await;
    assert_eq!(saved["name"], "小站");
    assert_eq!(site.act(Method::PATCH, "/template", json!({"layout": "text_first"})).await.0, 200);
    assert_eq!(site.get("/template").await["layout"], "text_first");

    let (status, gone) =
        site.act(Method::POST, &format!("{path}/disconnect"), json!({"confirmed": true})).await;
    assert_eq!((status, &gone["paused_subscriptions"]), (200, &json!(1)));
    assert_eq!(gone["channel"]["status"], "disabled");
}

#[tokio::test]
async fn 网页文件只从指定目录提供() {
    let directory = std::env::temp_dir().join(format!("papervane-web-{}", std::process::id()));
    std::fs::create_dir_all(directory.join("assets")).unwrap();
    std::fs::write(directory.join("index.html"), "<p>首页</p>").unwrap();
    std::fs::write(directory.join("assets/a.js"), "1").unwrap();
    std::fs::write(directory.join(".env"), "秘密").unwrap();
    let site = Site::start(Some(directory.clone())).await;
    let page = site.send(Method::GET, "/records", Value::Null).await;
    assert_eq!((page.status, &page.body), (200, &json!("<p>首页</p>")));
    assert!(page.headers.contains_key(header::CONTENT_SECURITY_POLICY));
    let script = site.send(Method::GET, "/assets/a.js", Value::Null).await;
    assert!(script.headers[header::CACHE_CONTROL].to_str().unwrap().contains("immutable"));
    // 支持压缩的浏览器拿到预先压好的那份。
    std::fs::write(directory.join("assets/a.js.gz"), "压缩").unwrap();
    let request = site.http.get(format!("{}/assets/a.js", site.base)).header(header::ACCEPT_ENCODING, "gzip");
    let packed = request.send().await.unwrap();
    assert_eq!(packed.headers()[header::CONTENT_ENCODING], "gzip");
    for missing in ["/.env", "/assets/b.js", "/%2e%2e/a.js", "/api/v1/nope"] {
        assert_eq!(site.send(Method::GET, missing, Value::Null).await.status, 404, "{missing}");
    }
    std::fs::remove_dir_all(directory).unwrap();
}
