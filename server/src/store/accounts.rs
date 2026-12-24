//! 用户、个人空间与权限。

use anyhow::Result;
use rusqlite::{Connection, params};

use super::{Role, exists, find, list, new_id};
use crate::clock;

/// 判断别名为 `u` 的用户此刻是不是平台管理员：
/// 运营者本人，或持有已兑换、未撤销、未过期的管理员私钥。
pub const IS_ADMIN: &str = "(u.telegram_id > 0 AND (u.is_platform_admin OR EXISTS (
    SELECT 1 FROM forward_keys k WHERE k.redeemed_by_user_id = u.id
    AND k.redeemed_at IS NOT NULL AND k.revoked_at IS NULL
    AND (k.expires_at IS NULL OR k.expires_at > strftime('%Y-%m-%d %H:%M:%f000', 'now')))))";

/// Telegram 消息里自带的发送者资料。
#[derive(Clone, Debug)]
pub struct Sender {
    pub id: i64,
    pub first_name: String,
    pub last_name: Option<String>,
    pub username: Option<String>,
}

#[derive(Clone, Debug)]
pub struct User {
    pub id: String,
    pub telegram_id: i64,
    pub admin: bool,
}

#[derive(Clone, Debug)]
pub struct Workspace {
    pub id: String,
    pub name: String,
    pub role: Role,
}

pub fn user_by_telegram(db: &Connection, telegram_id: i64) -> Result<Option<User>> {
    let sql =
        format!("SELECT u.id, u.telegram_id, {IS_ADMIN} FROM telegram_users u WHERE u.telegram_id = ?1");
    find(db, &sql, [telegram_id], |row| {
        Ok(User { id: row.get(0)?, telegram_id: row.get(1)?, admin: row.get(2)? })
    })
}

/// 更新资料，不碰权限。
pub fn upsert_user(db: &Connection, sender: &Sender) -> Result<User> {
    let cut = |value: &str, limit: usize| value.chars().take(limit).collect::<String>();
    db.execute(
        "INSERT INTO telegram_users (id, telegram_id, first_name, last_name, username, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)
         ON CONFLICT (telegram_id) DO UPDATE SET first_name = excluded.first_name,
         last_name = excluded.last_name, username = excluded.username, updated_at = excluded.updated_at",
        params![
            new_id(),
            sender.id,
            cut(&sender.first_name, 255),
            sender.last_name.as_deref().map(|v| cut(v, 255)),
            sender.username.as_deref().map(|v| cut(v, 64)),
            clock::now_text(),
        ],
    )?;
    Ok(user_by_telegram(db, sender.id)?.expect("刚写入的用户一定存在"))
}

/// 配置里的运营者成为平台管理员。换人时撤下原来由配置授予的管理员。
pub fn grant_owner(db: &Connection, telegram_id: i64) -> Result<()> {
    if user_by_telegram(db, telegram_id)?.is_none() {
        let sender =
            Sender { id: telegram_id, first_name: "运营者".into(), last_name: None, username: None };
        upsert_user(db, &sender)?;
    }
    db.execute(
        "UPDATE telegram_users SET is_platform_admin = (telegram_id = ?1)
         WHERE is_platform_admin != (telegram_id = ?1)",
        [telegram_id],
    )?;
    Ok(())
}

pub fn ensure_personal_workspace(db: &Connection, user: &User, sender: &Sender) -> Result<()> {
    if exists(db, "SELECT 1 FROM workspaces WHERE personal_owner_user_id = ?1", [&user.id])? {
        return Ok(());
    }
    let name = [Some(sender.first_name.as_str()), sender.last_name.as_deref()];
    let name = name.into_iter().flatten().collect::<Vec<_>>().join(" ");
    let name = if name.trim().is_empty() { "Telegram 用户" } else { name.trim() };
    let name: String = format!("{name}的工作空间").chars().take(120).collect();
    let (workspace, now) = (new_id(), clock::now_text());
    db.execute(
        "INSERT INTO workspaces (id, name, personal_owner_user_id, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?4)",
        params![workspace, name, user.id, now],
    )?;
    db.execute(
        "INSERT INTO workspace_members (id, workspace_id, user_id, role, created_at)
         VALUES (?1, ?2, ?3, 'owner', ?4)",
        params![new_id(), workspace, user.id, now],
    )?;
    Ok(())
}

/// 本人能进入的空间，自己的个人空间排第一。
pub fn workspaces(db: &Connection, user: &User) -> Result<Vec<Workspace>> {
    let sql = "SELECT w.id, w.name, m.role FROM workspaces w
        LEFT JOIN workspace_members m ON m.workspace_id = w.id AND m.user_id = ?1
        WHERE m.id IS NOT NULL OR ?2
        ORDER BY w.personal_owner_user_id IS NOT ?1, w.created_at, w.id";
    list(db, sql, params![user.id, user.admin], |row| {
        let role: Option<String> = row.get(2)?;
        let role = if user.admin { Role::Owner } else { Role::parse(role.as_deref().unwrap_or_default()) };
        Ok(Workspace { id: row.get(0)?, name: row.get(1)?, role })
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::Store;

    fn sender(id: i64) -> Sender {
        Sender { id, first_name: "小明".into(), last_name: None, username: None }
    }

    #[test]
    fn 运营者换人后旧管理员失效() {
        let store = Store::in_memory().unwrap();
        store
            .write(|db| {
                grant_owner(db, 1)?;
                assert!(user_by_telegram(db, 1)?.unwrap().admin);
                grant_owner(db, 2)?;
                assert!(!user_by_telegram(db, 1)?.unwrap().admin);
                assert!(user_by_telegram(db, 2)?.unwrap().admin);
                Ok(())
            })
            .unwrap();
    }

    #[test]
    fn 普通人只看到自己的空间() {
        let store = Store::in_memory().unwrap();
        store
            .write(|db| {
                for id in [1, 2] {
                    let user = upsert_user(db, &sender(id))?;
                    ensure_personal_workspace(db, &user, &sender(id))?;
                    ensure_personal_workspace(db, &user, &sender(id))?;
                }
                let user = user_by_telegram(db, 1)?.unwrap();
                assert_eq!(workspaces(db, &user)?.len(), 1);
                grant_owner(db, 1)?;
                let user = user_by_telegram(db, 1)?.unwrap();
                assert_eq!(workspaces(db, &user)?.len(), 2);
                Ok(())
            })
            .unwrap();
    }

    #[test]
    fn 管理员私钥过期或撤销后不再有效() {
        let store = Store::in_memory().unwrap();
        store
            .write(|db| {
                let user = upsert_user(db, &sender(1))?;
                let admin = |db: &Connection| user_by_telegram(db, 1).unwrap().unwrap().admin;
                let later = clock::text(clock::now() + clock::seconds(60));
                db.execute(
                    "INSERT INTO forward_keys (id, token_hash, client_request_id, created_at, redeemed_at,
                     redeemed_by_user_id, expires_at) VALUES ('k', 'h', 'r', ?1, ?1, ?2, ?3)",
                    params![clock::now_text(), user.id, later],
                )?;
                assert!(admin(db));
                db.execute("UPDATE forward_keys SET expires_at = ?1", [clock::now_text()])?;
                std::thread::sleep(std::time::Duration::from_millis(3));
                assert!(!admin(db));
                db.execute(
                    "UPDATE forward_keys SET expires_at = NULL, revoked_at = ?1",
                    [clock::now_text()],
                )?;
                assert!(!admin(db));
                Ok(())
            })
            .unwrap();
    }
}
