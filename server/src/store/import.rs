//! 搬入旧版数据。旧文件只读不改，整个过程在一次事务里，出错就当没发生过。

use std::path::Path;

use anyhow::{Context, Result, bail, ensure};
use rusqlite::{Connection, OpenFlags};

use super::{Store, list};

/// 旧版最后一次改表的编号。表结构一致才能照搬。
const REVISION: &str = "20261221_0026";
/// 登录状态不搬，换新程序后重新登录即可。
const SKIPPED: &str = "web_sessions";

/// 搬过来的条数，供人核对。
#[derive(Debug, PartialEq, Eq)]
pub struct Moved {
    pub rules: i64,
    pub sources: i64,
    pub channels: i64,
    pub deliveries: i64,
    /// 搬家时还在发送途中，结果不明的条数。
    pub unsettled: i64,
}

impl Store {
    pub fn import(&self, old: &Path) -> Result<Moved> {
        inspect(old)?;
        let conn = self.lock();
        conn.execute("ATTACH DATABASE ?1 AS old", [old.to_str().context("文件路径含有无法识别的字符")?])?;
        let moved = copy(&conn);
        if moved.is_err() && !conn.is_autocommit() {
            conn.execute_batch("ROLLBACK")?;
        }
        conn.execute_batch("DETACH DATABASE old")?;
        moved
    }
}

/// 先用只读方式确认是完整的旧版数据。
fn inspect(old: &Path) -> Result<()> {
    let db =
        Connection::open_with_flags(old, OpenFlags::SQLITE_OPEN_READ_ONLY).context("打不开旧数据文件")?;
    let state: String = db.query_row("PRAGMA quick_check", [], |row| row.get(0)).context("这不是数据文件")?;
    ensure!(state == "ok", "旧数据文件已损坏，请重新导出");
    let revision: Option<String> =
        db.query_row("SELECT version_num FROM alembic_version", [], |row| row.get(0)).ok();
    match revision.as_deref() {
        Some(REVISION) => Ok(()),
        Some(_) => bail!("旧版还没升到最新，请先按旧版说明升级数据库，再重新导出"),
        None => bail!("这不是旧版的数据文件"),
    }
}

fn copy(db: &Connection) -> Result<Moved> {
    let count = |sql: &str| -> Result<i64> { Ok(db.query_row(sql, [], |row| row.get(0))?) };
    db.execute_batch("BEGIN IMMEDIATE; PRAGMA defer_foreign_keys=ON;")?;
    let tables = "SELECT n.name FROM main.sqlite_master n JOIN old.sqlite_master o ON o.name = n.name
        AND o.type = 'table' WHERE n.type = 'table' AND n.name NOT LIKE 'sqlite_%' AND n.name != ?1";
    let tables: Vec<String> = list(db, tables, [SKIPPED], |row| row.get(0))?;
    for table in &tables {
        ensure!(
            count(&format!("SELECT count(*) FROM main.\"{table}\""))? == 0,
            "新程序里已经有数据了。请先停掉服务，把数据目录改名留底，再重新导入"
        );
        let columns = "SELECT n.name FROM pragma_table_info(?1, 'main') n
            JOIN pragma_table_info(?1, 'old') o ON o.name = n.name";
        let columns: Vec<String> = list(db, columns, [table], |row| row.get(0))?;
        let columns = columns.iter().map(|name| format!("\"{name}\"")).collect::<Vec<_>>().join(", ");
        // 表名和列名来自本程序自己的建表文件。
        db.execute(
            &format!("INSERT INTO main.\"{table}\" ({columns}) SELECT {columns} FROM old.\"{table}\""),
            [],
        )
        .with_context(|| format!("旧数据与新表对不上：{table}"))?;
        let same = format!(
            "SELECT (SELECT count(*) FROM main.\"{table}\") = (SELECT count(*) FROM old.\"{table}\")"
        );
        ensure!(count(&same)? == 1, "搬过来的条数对不上：{table}");
    }
    let broken: Vec<String> =
        list(db, "SELECT \"table\" FROM pragma_foreign_key_check", [], |row| row.get(0))?;
    ensure!(broken.is_empty(), "旧数据前后对应不上，请重新导出：{}", broken.join("、"));
    let moved = Moved {
        rules: count("SELECT count(*) FROM main.subscriptions")?,
        sources: count("SELECT count(*) FROM main.workspace_x_sources")?,
        channels: count("SELECT count(*) FROM main.telegram_channels")?,
        deliveries: count("SELECT count(*) FROM main.delivery_tasks")?,
        unsettled: count("SELECT count(*) FROM main.delivery_tasks WHERE status = 'processing'")?,
    };
    db.execute_batch("COMMIT")?;
    Ok(moved)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{clock, store::grant_owner};

    /// 用同样的建表文件造一份旧数据。
    fn old_file(name: &str, revision: &str) -> std::path::PathBuf {
        let path = std::env::temp_dir().join(format!("papervane-{name}-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let store = Store::open(&path).unwrap();
        store.write(|db| grant_owner(db, 42)).unwrap();
        let now = clock::now_text();
        store
            .write(|db| {
                db.execute_batch(&format!(
                    "CREATE TABLE alembic_version (version_num TEXT);
                     INSERT INTO alembic_version VALUES ('{revision}');
                     INSERT INTO web_sessions (id, user_id, token_hash, expires_at, created_at)
                     SELECT 's', id, 'h', '{now}', '{now}' FROM telegram_users;
                     INSERT INTO x_sources (id, username, display_name, created_at, updated_at)
                     VALUES ('x', 'cat', '猫', '{now}', '{now}')"
                ))?;
                Ok(())
            })
            .unwrap();
        drop(store);
        path
    }

    #[test]
    fn 搬入后数据一致且只能搬一次() {
        let old = old_file("import", REVISION);
        let store = Store::in_memory().unwrap();
        store.import(&old).unwrap();
        let name: String = store
            .read(|db| Ok(db.query_row("SELECT display_name FROM x_sources", [], |row| row.get(0))?))
            .unwrap();
        assert_eq!(name, "猫");
        let sessions: i64 = store
            .read(|db| Ok(db.query_row("SELECT count(*) FROM web_sessions", [], |row| row.get(0))?))
            .unwrap();
        assert_eq!(sessions, 0);
        assert!(store.import(&old).unwrap_err().to_string().contains("已经有数据"));
        std::fs::remove_file(old).unwrap();
    }

    #[test]
    fn 不认识的文件和残缺数据都不留痕迹() {
        let store = Store::in_memory().unwrap();
        let old = old_file("stale", "20250101_0001");
        assert!(store.import(&old).unwrap_err().to_string().contains("升级"));
        let old = old_file("broken", REVISION);
        let db = Connection::open(&old).unwrap();
        db.execute_batch(
            "PRAGMA foreign_keys=OFF; UPDATE web_sessions SET id = 't';
            INSERT INTO workspace_x_sources (id, workspace_id, x_source_id, created_at, updated_at)
            VALUES ('w', 'gone', 'x', '2026-01-01 00:00:00.000000', '2026-01-01 00:00:00.000000');",
        )
        .unwrap();
        drop(db);
        assert!(store.import(&old).is_err());
        let users: i64 = store
            .read(|db| Ok(db.query_row("SELECT count(*) FROM telegram_users", [], |row| row.get(0))?))
            .unwrap();
        assert_eq!(users, 0);
        std::fs::remove_file(old).unwrap();
    }
}
