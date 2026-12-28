//! Bundled SQLite WAL read-only inspector and maintenance helpers.
//!
//! Never creates missing database files during read-only inspection so Studio
//! polling and `doctor` diagnostics leave user workspaces completely clean.

use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DatabaseHealth {
    pub name: String,
    pub path: String,
    pub exists: bool,
    pub size_bytes: u64,
    pub wal_bytes: u64,
    pub shm_bytes: u64,
    pub journal_mode: String,
    pub integrity_ok: bool,
    pub error: Option<String>,
    pub tables: BTreeMap<String, i64>,
}

const KNOWN_DBS: [(&str, &str); 7] = [
    ("runtime", "data/runtime.sqlite3"),
    ("actors", "data/actors.sqlite3"),
    ("media", "data/media.sqlite3"),
    ("emotion_history", "data/emotion_history.sqlite3"),
    ("image_context", "data/image_context.sqlite3"),
    ("memory_graph_legacy", "data/memory_graph.sqlite3"),
    ("identity", "data/main_chat/identity.sqlite3"),
];

/// Opens an existing SQLite database strictly in read-only mode (never creates files).
pub fn open_readonly(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(std::time::Duration::from_millis(1500))?;
    Ok(conn)
}

/// Inspects a single SQLite database without mutating it.
pub fn inspect_db(name: &str, path: &Path) -> DatabaseHealth {
    let mut health = DatabaseHealth {
        name: name.to_string(),
        path: path.display().to_string(),
        exists: path.is_file(),
        size_bytes: fs::metadata(path).map(|m| m.len()).unwrap_or(0),
        wal_bytes: fs::metadata(format!("{}-wal", path.display()))
            .map(|m| m.len())
            .unwrap_or(0),
        shm_bytes: fs::metadata(format!("{}-shm", path.display()))
            .map(|m| m.len())
            .unwrap_or(0),
        journal_mode: String::new(),
        integrity_ok: false,
        error: None,
        tables: BTreeMap::new(),
    };
    if !health.exists {
        return health;
    }

    let conn = match open_readonly(path) {
        Ok(c) => c,
        Err(e) => {
            health.error = Some(e.to_string());
            return health;
        }
    };

    health.journal_mode = conn
        .query_row("PRAGMA journal_mode", [], |r| r.get::<_, String>(0))
        .unwrap_or_default();

    match conn.query_row("PRAGMA quick_check(1)", [], |r| r.get::<_, String>(0)) {
        Ok(res) => {
            health.integrity_ok = res.eq_ignore_ascii_case("ok");
            if !health.integrity_ok {
                health.error = Some(format!("quick_check: {res}"));
            }
        }
        Err(e) => health.error = Some(format!("quick_check failed: {e}")),
    }

    let table_names: Vec<String> = conn
        .prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        .and_then(|mut stmt| {
            let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
            rows.collect::<rusqlite::Result<Vec<_>>>()
        })
        .unwrap_or_default();

    for tbl in table_names {
        // Strict identifier allowlist from sqlite_master + double-quote escaping.
        let safe = tbl.replace('"', "\"\"");
        let sql = format!("SELECT COUNT(*) FROM \"{safe}\"");
        if let Ok(cnt) = conn.query_row(&sql, [], |r| r.get::<_, i64>(0)) {
            health.tables.insert(tbl, cnt);
        }
    }
    health
}

/// Inspects all known QQBot SQLite databases under `home`.
pub fn inspect_all_dbs(home: &Path) -> Vec<DatabaseHealth> {
    let mut out = Vec::with_capacity(KNOWN_DBS.len() + 1);
    for (name, rel) in KNOWN_DBS {
        out.push(inspect_db(name, &home.join(rel)));
    }
    let bcast = home.join("data/broadcast/operations.sqlite3");
    if bcast.is_file() {
        out.push(inspect_db("broadcast_ops", &bcast));
    }
    out
}

/// Returns recent rows from an allowed table in read-only mode (enforces column allowlist).
pub fn read_table_preview(
    path: &Path,
    table: &str,
    order_col: Option<&str>,
    limit: usize,
) -> anyhow::Result<Vec<serde_json::Value>> {
    if !path.is_file() {
        return Ok(Vec::new());
    }
    let conn = open_readonly(path)?;
    let exists: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?1",
        [table],
        |r| r.get(0),
    )?;
    if exists == 0 {
        return Ok(Vec::new());
    }
    let safe_tbl = table.replace('"', "\"\"");
    let cols: Vec<String> = conn
        .prepare(&format!("PRAGMA table_info(\"{safe_tbl}\")"))?
        .query_map([], |r| r.get::<_, String>(1))?
        .collect::<rusqlite::Result<Vec<_>>>()?;

    let order_clause = match order_col {
        Some(col) if cols.iter().any(|c| c == col) => {
            format!(" ORDER BY \"{}\" DESC", col.replace('"', "\"\""))
        }
        _ => String::new(),
    };
    let capped = limit.clamp(1, 200);
    let sql = format!("SELECT * FROM \"{safe_tbl}\"{order_clause} LIMIT {capped}");
    let mut stmt = conn.prepare(&sql)?;
    let col_count = stmt.column_count();
    let names: Vec<String> = (0..col_count)
        .map(|i| stmt.column_name(i).unwrap_or("col").to_string())
        .collect();

    let rows = stmt.query_map([], |row| {
        let mut obj = serde_json::Map::new();
        for (idx, name) in names.iter().enumerate() {
            let val = match row.get_ref(idx)? {
                rusqlite::types::ValueRef::Null => serde_json::Value::Null,
                rusqlite::types::ValueRef::Integer(i) => serde_json::json!(i),
                rusqlite::types::ValueRef::Real(f) => serde_json::json!(f),
                rusqlite::types::ValueRef::Text(b) => {
                    let s = String::from_utf8_lossy(b);
                    let clipped = if s.chars().count() > 240 {
                        s.chars().take(240).collect::<String>() + "…"
                    } else {
                        s.into_owned()
                    };
                    serde_json::Value::String(clipped)
                }
                rusqlite::types::ValueRef::Blob(b) => {
                    serde_json::Value::String(format!("<blob {} bytes>", b.len()))
                }
            };
            obj.insert(name.clone(), val);
        }
        Ok(serde_json::Value::Object(obj))
    })?;

    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

/// Checks whether a legacy `memory_graph.sqlite3` exists alongside unified `identity.sqlite3`.
pub fn has_split_memory_graph(home: &Path) -> bool {
    home.join("data/memory_graph.sqlite3").is_file()
        && home.join("data/main_chat/identity.sqlite3").is_file()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn inspect_db_handles_missing_and_valid_wal_db() {
        let dir = std::env::temp_dir().join(format!("qqbot_db_test_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let missing = dir.join("nope.sqlite3");
        let h_missing = inspect_db("missing", &missing);
        assert!(!h_missing.exists);
        assert!(!missing.exists());

        let db = dir.join("sample.sqlite3");
        {
            let conn = Connection::open(&db).unwrap();
            conn.execute_batch("PRAGMA journal_mode=WAL; CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT); INSERT INTO items(val) VALUES('hello');").unwrap();
        }
        let h = inspect_db("sample", &db);
        assert!(h.exists);
        assert!(h.integrity_ok);
        assert_eq!(h.journal_mode.to_ascii_lowercase(), "wal");
        assert_eq!(h.tables.get("items"), Some(&1));

        let rows = read_table_preview(&db, "items", Some("id; DROP TABLE items--"), 10).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["val"], "hello");
        let _ = fs::remove_dir_all(&dir);
    }
}
