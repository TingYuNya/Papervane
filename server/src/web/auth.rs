//! Telegram 小程序登录与会话。会话凭证只存摘要，数据文件泄露也无法冒充登录。

use std::collections::BTreeMap;

use anyhow::{Context, Result};
use axum::{
    Json,
    extract::{FromRequestParts, State},
    http::{HeaderMap, StatusCode, header, request::Parts},
    response::{AppendHeaders, IntoResponse, Response},
};
use rand::{Rng, distr::Alphanumeric};
use ring::hmac;
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{Answer, App, Body, Failure};
use crate::{
    clock,
    config::WebConfig,
    rules::{Kind, refuse_as},
    store::{IS_ADMIN, Sender, User, audit, find, new_id, upsert_user, workspaces},
};

const COOKIE: &str = "relaydesk_session";

/// 请求里带来的会话凭证摘要。是否有效要到数据文件里查。
pub(super) struct Caller(String);

fn digest(token: &str) -> String {
    Sha256::digest(token).iter().map(|byte| format!("{byte:02x}")).collect()
}

fn token(headers: &HeaderMap) -> Option<&str> {
    let cookies = headers.get_all(header::COOKIE).iter().filter_map(|value| value.to_str().ok());
    let mut pairs = cookies.flat_map(|line| line.split(';')).filter_map(|pair| pair.trim().split_once('='));
    pairs.find(|(name, _)| *name == COOKIE).map(|(_, value)| value)
}

impl<S: Send + Sync> FromRequestParts<S> for Caller {
    type Rejection = Failure;

    async fn from_request_parts(parts: &mut Parts, _: &S) -> Result<Self, Failure> {
        match token(&parts.headers) {
            Some(token) => Ok(Self(digest(token))),
            None => Err(Failure(StatusCode::UNAUTHORIZED, "未登录或会话已过期".into())),
        }
    }
}

pub fn current_user(db: &Connection, caller: &Caller) -> Result<User> {
    let sql = format!(
        "SELECT u.id, u.telegram_id, {IS_ADMIN} FROM web_sessions s JOIN telegram_users u ON u.id = s.user_id
         WHERE s.token_hash = ?1 AND s.revoked_at IS NULL AND s.expires_at > ?2 AND NOT s.is_demo
         AND u.telegram_id > 0"
    );
    let user = find(db, &sql, [&caller.0, &clock::now_text()], |row| {
        Ok(User { id: row.get(0)?, telegram_id: row.get(1)?, admin: row.get(2)? })
    })?;
    user.map_or_else(|| refuse_as(Kind::Unknown, "未登录或会话已过期"), Ok)
}

/// 本人资料和可进入的空间。
fn profile(db: &Connection, user: &User) -> Result<Value> {
    let spaces = super::workspace::list(db, user)?;
    let manages = workspaces(db, user)?.iter().any(|space| space.role.manages());
    let role = match (user.admin, manages, spaces.is_empty()) {
        (true, ..) => "owner",
        (_, true, _) => "admin",
        (_, _, false) => "member",
        _ => "pending",
    };
    let sql = "SELECT first_name, last_name, username, photo_url FROM telegram_users WHERE id = ?1";
    let details = find(db, sql, [&user.id], |row| {
        Ok(json!({
            "id": user.id,
            "telegram_id": user.telegram_id,
            "first_name": row.get::<_, String>(0)?,
            "last_name": row.get::<_, Option<String>>(1)?,
            "username": row.get::<_, Option<String>>(2)?,
            "photo_url": row.get::<_, Option<String>>(3)?,
            "is_platform_admin": user.admin,
            "is_platform_owner": user.admin,
            "account_role": role,
        }))
    })?;
    Ok(json!({"user": details, "current_workspace": spaces.first(), "workspaces": spaces}))
}

#[derive(Deserialize)]
struct WebAppUser {
    id: i64,
    first_name: String,
    last_name: Option<String>,
    username: Option<String>,
    photo_url: Option<String>,
}

/// 核对小程序登录数据的签名和时间。算法见 Telegram 官方文档「Validating data received via the Mini App」。
fn verify(init_data: &str, bot_token: &str, max_age: i64, now: i64) -> Result<WebAppUser, &'static str> {
    let mut fields = BTreeMap::new();
    for (key, value) in url::form_urlencoded::parse(init_data.as_bytes()) {
        if fields.insert(key.into_owned(), value.into_owned()).is_some() {
            return Err("Telegram 登录数据包含重复字段");
        }
    }
    let hash = fields.remove("hash").ok_or("Telegram 登录数据缺少必要字段")?;
    let signature: Option<Vec<u8>> = (hash.len() == 64 && hash.is_ascii())
        .then(|| (0..64).step_by(2).map(|at| u8::from_str_radix(&hash[at..at + 2], 16).ok()).collect())
        .flatten();
    let signature = signature.ok_or("Telegram 登录签名格式错误")?;
    let lines: Vec<String> = fields.iter().map(|(key, value)| format!("{key}={value}")).collect();
    let secret = hmac::sign(&hmac::Key::new(hmac::HMAC_SHA256, b"WebAppData"), bot_token.as_bytes());
    let key = hmac::Key::new(hmac::HMAC_SHA256, secret.as_ref());
    hmac::verify(&key, lines.join("\n").as_bytes(), &signature).map_err(|_| "Telegram 登录签名无效")?;

    let issued: i64 =
        fields.get("auth_date").and_then(|at| at.parse().ok()).ok_or("Telegram 登录时间格式错误")?;
    // 两边时钟可能差几秒。
    if !(-30..=max_age).contains(&(now - issued)) {
        return Err("Telegram 登录数据已过期，请关闭后重新打开");
    }
    let user = fields.get("user").and_then(|raw| serde_json::from_str::<WebAppUser>(raw).ok());
    user.filter(|user| user.id > 0 && !user.first_name.trim().is_empty()).ok_or("Telegram 用户资料格式错误")
}

fn cookie(config: &WebConfig, token: &str, seconds: i64) -> AppendHeaders<[(header::HeaderName, String); 1]> {
    // Telegram 网页版把小程序放在内嵌框里，需要 SameSite=None 才能保持登录。
    // 由此带来的跨站风险由 `guard` 里的来源核对挡住。
    let site = if config.origin.starts_with("https:") { "SameSite=None; Secure" } else { "SameSite=Lax" };
    let value = format!("{COOKIE}={token}; Path=/; Max-Age={seconds}; HttpOnly; {site}");
    AppendHeaders([(header::SET_COOKIE, value)])
}

#[derive(Deserialize)]
pub struct Login {
    init_data: String,
}

pub async fn login(State(web): App, Body(login): Body<Login>) -> Result<Response, Failure> {
    let config = &web.config;
    let now = clock::now();
    let user = verify(&login.init_data, web.bot_token.expose(), config.login_seconds, now.timestamp())
        .map_err(|message| Failure(StatusCode::UNAUTHORIZED, message.into()))?;
    let token: String = rand::rng().sample_iter(Alphanumeric).take(48).map(char::from).collect();
    let mut body = web.store.write(|db| {
        let sender = Sender {
            id: user.id,
            first_name: user.first_name,
            last_name: user.last_name,
            username: user.username,
        };
        let account = upsert_user(db, &sender)?;
        let photo = user.photo_url.filter(|url| url.starts_with("https://") && url.len() <= 4096);
        db.execute("UPDATE telegram_users SET photo_url = ?2 WHERE id = ?1", params![account.id, photo])?;
        // 顺手清掉过期的会话。
        db.execute("DELETE FROM web_sessions WHERE expires_at < ?1", [clock::text(now)])?;
        let expires = clock::text(now + clock::seconds(config.session_seconds));
        db.execute(
            "INSERT INTO web_sessions (id, user_id, token_hash, is_demo, expires_at, created_at)
             VALUES (?1, ?2, ?3, 0, ?4, ?5)",
            params![new_id(), account.id, digest(&token), expires, clock::text(now)],
        )?;
        audit(db, "auth.telegram_mini_app.login", Some(&account.id), None, ("web_session", ""))?;
        profile(db, &account)
    })?;
    body["authenticated"] = true.into();
    Ok((cookie(config, &token, config.session_seconds), Json(body)).into_response())
}

pub async fn me(State(web): App, caller: Caller) -> Answer {
    Ok(Json(web.store.read(|db| profile(db, &current_user(db, &caller)?))?))
}

pub async fn logout(State(web): App, caller: Caller) -> Result<Response, Failure> {
    web.store.write(|db| {
        let user = current_user(db, &caller)?;
        db.execute(
            "UPDATE web_sessions SET revoked_at = ?2 WHERE token_hash = ?1",
            [&caller.0, &clock::now_text()],
        )?;
        audit(db, "auth.logout", Some(&user.id), None, ("web_session", "")).context("无法记录退出")
    })?;
    Ok((StatusCode::NO_CONTENT, cookie(&web.config, "", 0)).into_response())
}

/// 按官方算法造一份登录数据，供演示和测试使用。
#[doc(hidden)]
pub fn sign_login(bot_token: &str, user: &Value, issued: i64) -> String {
    let user = user.to_string();
    let check = format!("auth_date={issued}\nuser={user}");
    let secret = hmac::sign(&hmac::Key::new(hmac::HMAC_SHA256, b"WebAppData"), bot_token.as_bytes());
    let tag = hmac::sign(&hmac::Key::new(hmac::HMAC_SHA256, secret.as_ref()), check.as_bytes());
    let hash: String = tag.as_ref().iter().map(|byte| format!("{byte:02x}")).collect();
    url::form_urlencoded::Serializer::new(String::new())
        .append_pair("auth_date", &issued.to_string())
        .append_pair("user", &user)
        .append_pair("hash", &hash)
        .finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 登录数据要签名正确且没过期() {
        let user = json!({"id": 7, "first_name": "小林"});
        let data = sign_login("1:key", &user, 1000);
        assert_eq!(verify(&data, "1:key", 60, 1010).ok().unwrap().id, 7);
        assert!(verify(&data, "1:other", 60, 1010).is_err());
        assert!(verify(&data, "1:key", 60, 1061).is_err());
        assert!(verify(&data, "1:key", 60, 900).is_err());
        assert!(verify(&data.replace("%22id%22%3A7", "%22id%22%3A8"), "1:key", 60, 1010).is_err());
        assert!(verify(&format!("{data}&auth_date=1000"), "1:key", 60, 1010).is_err());
        assert!(verify("hash=zz", "1:key", 60, 1010).is_err());
    }
}
