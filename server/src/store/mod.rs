//! 数据存储：一个 SQLite 文件，兼作任务队列。
//!
//! 进程内只有一个连接，由互斥锁排队使用。每次写入都是完整事务，断电后要么全有要么全无。
//! 约定：持锁期间不等待网络（编译期由 clippy 的 `await_holding_lock` 把关）。

mod accounts;
mod import;
mod models;

use std::{
    path::Path,
    sync::{
        Mutex, MutexGuard, PoisonError,
        atomic::{AtomicI64, Ordering},
    },
};

use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Row, Transaction, TransactionBehavior, params};
use tokio::sync::Notify;

pub use accounts::*;
pub use models::*;

use crate::clock;

/// 结构版本。以后加表加列时递增，并在 `migrate` 里补一步，禁止删改旧列。
const SCHEMA_VERSION: i64 = 2;

pub struct Store {
    conn: Mutex<Connection>,
    /// 有新任务或任务被唤醒时响一声，投递模块不必频繁空转。
    pub work: Notify,
    pub pulse: Pulse,
}

/// 采集和投递最近一次正常转动的时刻，供状态页判断是否还活着。0 表示还没转过。
#[derive(Default)]
pub struct Pulse {
    pub collector: AtomicI64,
    pub worker: AtomicI64,
}

impl Pulse {
    pub fn beat(clock: &AtomicI64) {
        clock.store(clock::now().timestamp(), Ordering::Relaxed);
    }
}

impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).context("无法创建数据目录")?;
        }
        let conn = Connection::open(path).context("无法打开数据文件")?;
        // WAL 加 FULL：每次提交都落盘。发送回执不能因断电丢失，否则可能重复发帖。
        conn.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;")?;
        restrict(path)?;
        Self::prepare(conn)
    }

    /// 只存在于内存，供测试和演示使用。
    pub fn in_memory() -> Result<Self> {
        Self::prepare(Connection::open_in_memory()?)
    }

    fn prepare(mut conn: Connection) -> Result<Self> {
        conn.set_prepared_statement_cache_capacity(64);
        conn.busy_timeout(std::time::Duration::from_secs(5))?;
        // 页面缓存限制在约 1 MB，省内存。
        conn.execute_batch("PRAGMA foreign_keys=ON; PRAGMA cache_size=-1024; PRAGMA temp_store=FILE;")?;
        migrate(&mut conn)?;
        Ok(Self { conn: Mutex::new(conn), work: Notify::new(), pulse: Pulse::default() })
    }

    fn lock(&self) -> MutexGuard<'_, Connection> {
        // 某次操作崩溃时事务已自动回滚，连接仍可继续使用。
        self.conn.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn read<T>(&self, work: impl FnOnce(&Connection) -> Result<T>) -> Result<T> {
        work(&self.lock())
    }

    /// 整段成功才提交，中途出错全部撤销。
    pub fn write<T>(&self, work: impl FnOnce(&Transaction) -> Result<T>) -> Result<T> {
        let mut conn = self.lock();
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let value = work(&tx)?;
        tx.commit()?;
        Ok(value)
    }
}

fn migrate(conn: &mut Connection) -> Result<()> {
    let version: i64 = conn.query_row("PRAGMA user_version", [], |row| row.get(0))?;
    ensure!(version <= SCHEMA_VERSION, "数据文件来自更新的版本，请先升级程序");
    if version < 1 {
        let tx = conn.transaction()?;
        tx.execute_batch(include_str!("schema.sql"))?;
        tx.pragma_update(None, "user_version", 1)?;
        tx.commit()?;
    }
    if version < 2 {
        let tx = conn.transaction()?;
        tx.execute_batch(include_str!("002_rule_preferences.sql"))?;
        tx.pragma_update(None, "user_version", 2)?;
        tx.commit()?;
    }
    Ok(())
}

/// 数据文件只允许本用户读写。
#[cfg(unix)]
fn restrict(path: &Path) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).context("无法收紧数据文件权限")
}

#[cfg(not(unix))]
fn restrict(_: &Path) -> Result<()> {
    Ok(())
}

pub fn new_id() -> String {
    uuid::Uuid::new_v4().to_string()
}

/// 查一行，没有就返回空。
pub fn find<T>(
    db: &Connection,
    sql: &str,
    args: impl rusqlite::Params,
    map: impl FnOnce(&Row) -> rusqlite::Result<T>,
) -> Result<Option<T>> {
    Ok(db.prepare_cached(sql)?.query_row(args, map).optional()?)
}

/// 查多行。
pub fn list<T>(
    db: &Connection,
    sql: &str,
    args: impl rusqlite::Params,
    map: impl FnMut(&Row) -> rusqlite::Result<T>,
) -> Result<Vec<T>> {
    Ok(db.prepare_cached(sql)?.query_map(args, map)?.collect::<rusqlite::Result<_>>()?)
}

pub fn exists(db: &Connection, sql: &str, args: impl rusqlite::Params) -> Result<bool> {
    Ok(db.prepare_cached(sql)?.exists(args)?)
}

pub fn audit(
    db: &Connection,
    action: &str,
    actor: Option<&str>,
    workspace: Option<&str>,
    target: (&str, &str),
) -> Result<()> {
    db.execute(
        "INSERT INTO audit_logs (id, actor_user_id, workspace_id, action, target_type, target_id, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
        params![new_id(), actor, workspace, action, target.0, target.1, clock::now_text()],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 从首版升级保留原记录并启用规则偏好() {
        let mut db = Connection::open_in_memory().unwrap();
        db.execute_batch(include_str!("schema.sql")).unwrap();
        db.pragma_update(None, "user_version", 1).unwrap();
        grant_owner(&db, 42).unwrap();
        migrate(&mut db).unwrap();
        migrate(&mut db).unwrap();
        assert!(user_by_telegram(&db, 42).unwrap().unwrap().admin);
        assert!(!exists(&db, "SELECT 1 FROM rule_preferences", []).unwrap());
        assert_eq!(db.query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0)).unwrap(), 2);
    }

    #[test]
    fn 重复打开不丢数据且失败会整体撤销() {
        let dir = std::env::temp_dir().join(format!("papervane-{}", new_id()));
        let path = dir.join("test.sqlite3");
        {
            let store = Store::open(&path).unwrap();
            store.write(|db| audit(db, "保留", None, None, ("t", "1"))).unwrap();
            let failed = store.write(|db| {
                audit(db, "撤销", None, None, ("t", "2"))?;
                anyhow::bail!("模拟中途出错");
                #[allow(unreachable_code)]
                Ok(())
            });
            assert!(failed.is_err());
        }
        let store = Store::open(&path).unwrap();
        let rows = store
            .read(|db| list(db, "SELECT action FROM audit_logs", [], |row| row.get::<_, String>(0)))
            .unwrap();
        assert_eq!(rows, ["保留"]);
        std::fs::remove_dir_all(dir).unwrap();
    }
}
