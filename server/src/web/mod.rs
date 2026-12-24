//! 网页接口，可选。没填网页地址时整个模块不启动，不占端口也不占内存。
//!
//! 路径和字段沿用旧版，业务规则全部来自 `manage`，这里只负责验明身份和转换格式。

mod auth;
mod channels;
mod deliveries;
mod files;
mod rules;
mod sources;
mod workspace;

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, PoisonError},
    time::Duration,
};

use anyhow::{Context, Result};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, FromRequest, FromRequestParts, Query, Request, State},
    http::{HeaderValue, Method, StatusCode, header, request::Parts},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use rusqlite::Connection;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use tokio::{net::TcpListener, sync::watch, time::Instant};

use crate::{
    clock,
    config::{Secret, WebConfig},
    manage::Actor,
    rules::{Kind, Refused, refuse_as},
    source::PostSource,
    store::{Role, Store, User, workspaces},
};
use auth::Caller;
#[doc(hidden)]
pub use auth::sign_login;

pub struct Web {
    pub store: Arc<Store>,
    pub source: Arc<dyn PostSource>,
    pub bot_token: Secret,
    pub bot_username: String,
    pub config: WebConfig,
    /// 采集间隔，用来判断采集是否还在正常转动。
    pub poll_seconds: i64,
    pub lookups: Lookups,
}

/// 每人两次查询 X 账号至少隔 2 秒，免得有人把公共采集额度耗光。
#[derive(Default)]
pub struct Lookups(Mutex<HashMap<String, Instant>>);

impl Lookups {
    fn allow(&self, user: &str) -> bool {
        const GAP: Duration = Duration::from_secs(2);
        let mut recent = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        recent.retain(|_, at| at.elapsed() < GAP);
        if recent.contains_key(user) {
            return false;
        }
        recent.insert(user.to_owned(), Instant::now());
        true
    }
}

type App = State<Arc<Web>>;
type Answer = Result<Json<Value>, Failure>;

/// 当前用户与所在空间。每次请求都重新核对，权限变化立即生效。
struct Me {
    user: User,
    space: String,
    role: Role,
}

impl Me {
    fn actor(&self) -> Actor<'_> {
        Actor { user: &self.user, space: &self.space, role: self.role }
    }
}

impl Web {
    fn enter(&self, db: &Connection, caller: &Caller, space: &str) -> Result<Me> {
        let user = auth::current_user(db, caller)?;
        match workspaces(db, &user)?.into_iter().find(|item| item.id == space) {
            Some(found) => Ok(Me { user, space: found.id, role: found.role }),
            // 不透露空间是否存在。
            None => refuse_as(Kind::Missing, "工作空间不存在"),
        }
    }

    fn view(
        &self,
        caller: &Caller,
        space: &str,
        work: impl FnOnce(&Connection, &Me) -> Result<Value>,
    ) -> Answer {
        Ok(Json(self.store.read(|db| work(db, &self.enter(db, caller, space)?))?))
    }

    /// 核对身份和修改放在同一次事务里。
    fn change(
        &self,
        caller: &Caller,
        space: &str,
        work: impl FnOnce(&Connection, &Me) -> Result<Value>,
    ) -> Answer {
        Ok(Json(self.store.write(|db| work(db, &self.enter(db, caller, space)?))?))
    }
}

/// 出错时的答复，格式与旧版一致。
struct Failure(StatusCode, String);

impl From<anyhow::Error> for Failure {
    fn from(error: anyhow::Error) -> Self {
        let Some(Refused(message, kind)) = error.downcast_ref::<Refused>() else {
            log::error!("网页请求没有完成，请检查数据文件和磁盘空间");
            return Self(StatusCode::INTERNAL_SERVER_ERROR, "服务暂时出错，请稍后重试".into());
        };
        let status = match kind {
            Kind::Unknown => StatusCode::UNAUTHORIZED,
            Kind::Denied => StatusCode::FORBIDDEN,
            Kind::Missing => StatusCode::NOT_FOUND,
            Kind::Conflict => StatusCode::CONFLICT,
            Kind::Invalid => StatusCode::UNPROCESSABLE_ENTITY,
            Kind::Busy => StatusCode::TOO_MANY_REQUESTS,
            Kind::Unavailable => StatusCode::SERVICE_UNAVAILABLE,
        };
        Self(status, message.clone())
    }
}

impl IntoResponse for Failure {
    fn into_response(self) -> Response {
        (self.0, Json(json!({"detail": self.1}))).into_response()
    }
}

fn malformed() -> Failure {
    Failure(StatusCode::UNPROCESSABLE_ENTITY, "请求格式无效".into())
}

/// JSON 请求体。
struct Body<T>(T);

impl<S: Send + Sync, T: DeserializeOwned> FromRequest<S> for Body<T> {
    type Rejection = Failure;

    async fn from_request(request: Request, state: &S) -> Result<Self, Failure> {
        let bytes = Bytes::from_request(request, state).await.map_err(|_| malformed())?;
        serde_json::from_slice(&bytes).map(Self).map_err(|_| malformed())
    }
}

/// 网址里的查询参数。
struct Params<T>(T);

impl<S: Send + Sync, T: DeserializeOwned> FromRequestParts<S> for Params<T> {
    type Rejection = Failure;

    async fn from_request_parts(parts: &mut Parts, _: &S) -> Result<Self, Failure> {
        Query::try_from_uri(&parts.uri).map(|Query(value)| Self(value)).map_err(|_| malformed())
    }
}

/// 用户看到那一页时的更新时间，可不传。
#[derive(serde::Deserialize)]
struct Seen {
    expected_updated_at: Option<String>,
}

impl Seen {
    fn text(&self) -> Result<Option<String>> {
        let Some(raw) = &self.expected_updated_at else { return Ok(None) };
        // 没转义的加号会被解成空格。
        match clock::parse_foreign(&raw.replace(' ', "+")) {
            Some(stamp) => Ok(Some(clock::text(stamp))),
            None => refuse_as(Kind::Invalid, "更新时间无效，请刷新后重试"),
        }
    }
}

/// 数据文件里的时间转成网页用的标准写法，精确到微秒。
fn time(value: Option<String>) -> Value {
    value
        .as_deref()
        .and_then(clock::parse)
        .map(|at| at.format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string())
        .into()
}

pub fn router(web: Arc<Web>) -> Router {
    let space = Router::new()
        .route("/", get(workspace::show))
        .route("/overview", get(workspace::overview))
        .route("/settings", get(workspace::settings).patch(workspace::save_settings))
        .route("/template", get(workspace::template).patch(workspace::save_template))
        .route("/channel-connection", get(channels::connection))
        .route("/channels", get(channels::all))
        .route("/channels/{id}", get(channels::one).patch(channels::update))
        .route("/channels/{id}/details", get(channels::details))
        .route("/channels/{id}/disconnect", post(channels::disconnect))
        .route("/x-sources", get(sources::all).post(sources::add))
        .route("/x-sources/{id}", get(sources::one).patch(sources::update))
        .route("/x-sources/{id}/verify", post(sources::verify))
        .route("/x-sources/{id}/unfollow", post(sources::unfollow))
        .route("/subscriptions", get(rules::all).post(rules::create))
        .route("/subscriptions/preview", post(rules::preview))
        .route("/subscriptions/{id}", get(rules::one).patch(rules::update).delete(rules::delete))
        .route("/deliveries", get(deliveries::recent))
        .route("/deliveries/page", get(deliveries::page))
        .route("/deliveries/{id}", get(deliveries::one))
        .route("/deliveries/{id}/review", post(deliveries::review));
    Router::new()
        .route("/health/live", get(|| async { Json(json!({"status": "alive", "service": "api"})) }))
        .route("/health/ready", get(workspace::ready))
        .route("/api/v1/system/status", get(workspace::system))
        .route("/api/v1/auth/methods", get(|| async { Json(json!({"telegram_browser": false})) }))
        .route("/api/v1/auth/telegram/mini-app", post(auth::login))
        .route("/api/v1/auth/me", get(auth::me))
        .route("/api/v1/auth/logout", post(auth::logout))
        .route("/api/v1/workspaces", get(workspace::all))
        .nest("/api/v1/workspaces/{space}", space)
        .fallback(files::serve)
        .layer(DefaultBodyLimit::max(64 * 1024))
        .layer(middleware::from_fn_with_state(web.clone(), guard))
        .with_state(web)
}

/// 所有请求都经过这里：写操作核对来源，答复统一加安全头。
async fn guard(State(web): App, request: Request, next: Next) -> Response {
    let writing = !matches!(*request.method(), Method::GET | Method::HEAD);
    let is_api = request.uri().path().starts_with("/api/");
    let mut origins = request.headers().get_all(header::ORIGIN).iter();
    let trusted =
        origins.next().is_some_and(|value| value == web.config.origin.as_str()) && origins.next().is_none();
    let mut response = if writing && !trusted {
        // 登录凭证会被浏览器自动带上，必须确认请求是从本站页面发起的。
        Failure(StatusCode::FORBIDDEN, "请求来源无效".into()).into_response()
    } else {
        next.run(request).await
    };
    let headers = response.headers_mut();
    headers.insert(header::X_CONTENT_TYPE_OPTIONS, HeaderValue::from_static("nosniff"));
    headers.insert(header::REFERRER_POLICY, HeaderValue::from_static("no-referrer"));
    if is_api {
        headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    }
    response
}

pub async fn listen(web: &Web) -> Result<TcpListener> {
    TcpListener::bind(web.config.listen).await.context("网页端口被占用或不可用，请更换 API_PORT")
}

pub async fn serve(web: Arc<Web>, listener: TcpListener, mut stop: watch::Receiver<bool>) {
    let signal = async move { _ = stop.wait_for(|stop| *stop).await };
    if axum::serve(listener, router(web)).with_graceful_shutdown(signal).await.is_err() {
        log::error!("网页服务意外停止，机器人和转发不受影响");
    }
}
