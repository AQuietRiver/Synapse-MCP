//! Read/write SQLite access for the dashboard.
//!
//! The MCP server (Python) and this app share one WAL-mode database file.
//! WAL + a busy timeout means neither side blocks the other for reads, and
//! the occasional concurrent write is serialized rather than failing.
//!
//! Deleting a memory must remove its row from BOTH `memories` and the
//! `vec_memories` virtual table (a privacy requirement — the embedding must
//! actually leave disk). Touching a vec0 virtual table requires the sqlite_vec
//! extension to be loaded on the connection, so we load `vec0.dll` here.
//!
//! IMPORTANT: these functions run across the WebView2 FFI boundary, where a
//! panic cannot unwind and would abort the process. Every command returns a
//! `Result<_, String>` so failures surface to JS instead of crashing.

use std::path::PathBuf;

use rusqlite::{Connection, OpenFlags};
use serde::Serialize;

const DB_SUFFIX: &str = ".config/local_memory_mcp/memory.db";
const VEC_INIT_ENTRY: &str = "sqlite3_vec_init";

const DECAY_HALFLIFE_DAYS: f64 = 30.0;
const ACCESS_BOOST_PER_HIT: f64 = 0.05;
const ACCESS_BOOST_CAP: f64 = 0.5;

/// Resolved path to the bundled `vec0.dll`, stored in Tauri managed state.
pub struct VecExtension(pub PathBuf);

#[derive(Serialize)]
pub struct MemoryRow {
    pub id: i64,
    pub content: String,
    pub metadata: String,
    pub project_tag: String,
    pub created_at: String,
    pub access_count: i64,
    pub score: i64,
}

#[derive(Serialize)]
pub struct ActivityRow {
    pub id: i64,
    pub ts: String,
    pub tool: String,
    pub project_tag: String,
    pub detail: String,
    pub result: String,
}

// ---------------------------------------------------------------------------
// Connection helpers
// ---------------------------------------------------------------------------

fn db_path() -> Result<PathBuf, String> {
    dirs::home_dir()
        .map(|h| h.join(DB_SUFFIX))
        .ok_or_else(|| "cannot resolve home directory".to_string())
}

/// Open a read-only connection. The sqlite_vec extension is NOT needed for
/// reads against the plain `memories`/`activity_log`/`blacklist` tables.
fn open_ro() -> Result<Connection, String> {
    let conn = Connection::open_with_flags(db_path()?, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| format!("open (ro): {e}"))?;
    conn.busy_timeout(std::time::Duration::from_secs(5))
        .map_err(|e| e.to_string())?;
    Ok(conn)
}

/// Open a read/write connection with sqlite_vec loaded, for delete/nuke.
fn open_rw(ext: &VecExtension) -> Result<Connection, String> {
    let conn = Connection::open_with_flags(
        db_path()?,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE,
    )
    .map_err(|e| format!("open (rw): {e}"))?;
    conn.busy_timeout(std::time::Duration::from_secs(5))
        .map_err(|e| e.to_string())?;
    unsafe {
        conn.load_extension_enable().map_err(|e| e.to_string())?;
        conn.load_extension(&ext.0, Some(VEC_INIT_ENTRY))
            .map_err(|e| format!("load vec0 ({}): {e}", ext.0.display()))?;
        conn.load_extension_disable().map_err(|e| e.to_string())?;
    }
    ensure_aux_tables(&conn)?;
    Ok(conn)
}

/// Create the plain (non-vector) tables the UI writes to, if a fresh DB exists
/// before the Python server has initialized its schema. Definitions mirror
/// memory_engine.py so the two never diverge.
fn ensure_aux_tables(conn: &Connection) -> Result<(), String> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS activity_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          TEXT    NOT NULL DEFAULT (datetime('now')),
            tool        TEXT    NOT NULL,
            project_tag TEXT    NOT NULL DEFAULT '',
            detail      TEXT    NOT NULL DEFAULT '',
            result      TEXT    NOT NULL DEFAULT ''
         );
         CREATE TABLE IF NOT EXISTS blacklist (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            term       TEXT    NOT NULL UNIQUE COLLATE NOCASE,
            created_at TEXT    NOT NULL DEFAULT (datetime('now'))
         );",
    )
    .map_err(|e| format!("ensure aux tables: {e}"))
}

/// Mirror of the Python engine's decay/importance score (0-100).
fn decay_score(created_at: &str, last_accessed_at: Option<&str>, access_count: i64) -> i64 {
    let basis = last_accessed_at.filter(|s| !s.is_empty()).unwrap_or(created_at);
    // SQLite datetime('now') format: "YYYY-MM-DD HH:MM:SS" (UTC).
    let parse = |s: &str| {
        chrono::NaiveDateTime::parse_from_str(s, "%Y-%m-%d %H:%M:%S")
            .ok()
            .map(|dt| dt.and_utc())
    };
    let ts = match parse(basis) {
        Some(t) => t,
        None => return 0,
    };
    let age_days =
        (chrono::Utc::now() - ts).num_seconds().max(0) as f64 / 86_400.0;
    let base = 0.5_f64.powf(age_days / DECAY_HALFLIFE_DAYS);
    let boost = (ACCESS_BOOST_PER_HIT * access_count as f64).min(ACCESS_BOOST_CAP);
    (100.0 * (base + boost).min(1.0)).round() as i64
}

// ---------------------------------------------------------------------------
// Read commands
// ---------------------------------------------------------------------------

/// Memory Vault: every stored memory (optionally filtered by tag), newest first.
#[tauri::command]
pub fn list_memories_full(
    project_tag: Option<String>,
    limit: usize,
) -> Result<Vec<MemoryRow>, String> {
    let conn = open_ro()?;
    let base = "SELECT id, content, metadata, project_tag, created_at, \
                access_count, last_accessed_at FROM memories";
    let (sql, has_tag) = match &project_tag {
        Some(_) => (
            format!("{base} WHERE project_tag = ?1 ORDER BY id DESC LIMIT ?2"),
            true,
        ),
        None => (format!("{base} ORDER BY id DESC LIMIT ?1"), false),
    };
    let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;

    let mapper = |row: &rusqlite::Row<'_>| {
        let created_at: String = row.get(4)?;
        let last_accessed: Option<String> = row.get(6)?;
        let access_count: i64 = row.get(5)?;
        Ok(MemoryRow {
            id: row.get(0)?,
            content: row.get(1)?,
            metadata: row.get(2)?,
            project_tag: row.get(3)?,
            score: decay_score(&created_at, last_accessed.as_deref(), access_count),
            created_at,
            access_count,
        })
    };

    let rows = if has_tag {
        let tag = project_tag.unwrap();
        let limit = limit as i64;
        stmt.query_map(rusqlite::params![tag, limit], mapper)
            .and_then(|m| m.collect::<rusqlite::Result<Vec<_>>>())
    } else {
        let limit = limit as i64;
        stmt.query_map(rusqlite::params![limit], mapper)
            .and_then(|m| m.collect::<rusqlite::Result<Vec<_>>>())
    };
    rows.map_err(|e| e.to_string())
}

/// Live Activity Feed: most recent tool invocations, newest first.
#[tauri::command]
pub fn list_activity(limit: usize) -> Result<Vec<ActivityRow>, String> {
    let conn = open_ro()?;
    let mut stmt = conn
        .prepare(
            "SELECT id, ts, tool, project_tag, detail, result
               FROM activity_log ORDER BY id DESC LIMIT ?1",
        )
        .map_err(|e| e.to_string())?;
    stmt.query_map(rusqlite::params![limit as i64], |row| {
        Ok(ActivityRow {
            id: row.get(0)?,
            ts: row.get(1)?,
            tool: row.get(2)?,
            project_tag: row.get(3)?,
            detail: row.get(4)?,
            result: row.get(5)?,
        })
    })
    .and_then(|m| m.collect::<rusqlite::Result<Vec<_>>>())
    .map_err(|e| e.to_string())
}

#[tauri::command]
pub fn list_project_tags() -> Result<Vec<String>, String> {
    let conn = open_ro()?;
    let mut stmt = conn
        .prepare("SELECT DISTINCT project_tag FROM memories ORDER BY project_tag")
        .map_err(|e| e.to_string())?;
    stmt.query_map([], |r| r.get::<_, String>(0))
        .and_then(|m| m.collect::<rusqlite::Result<Vec<_>>>())
        .map_err(|e| e.to_string())
}

#[tauri::command]
pub fn list_blacklist() -> Result<Vec<String>, String> {
    let conn = open_ro()?;
    let mut stmt = conn
        .prepare("SELECT term FROM blacklist ORDER BY term")
        .map_err(|e| e.to_string())?;
    stmt.query_map([], |r| r.get::<_, String>(0))
        .and_then(|m| m.collect::<rusqlite::Result<Vec<_>>>())
        .map_err(|e| e.to_string())
}

// ---------------------------------------------------------------------------
// Write commands (require sqlite_vec for the vector table)
// ---------------------------------------------------------------------------

/// Permanently delete a single memory and its embedding.
#[tauri::command]
pub fn delete_memory(ext: tauri::State<'_, VecExtension>, id: i64) -> Result<(), String> {
    let conn = open_rw(&ext)?;
    conn.execute("DELETE FROM vec_memories WHERE rowid = ?1", [id])
        .map_err(|e| format!("delete vector: {e}"))?;
    conn.execute("DELETE FROM memories WHERE id = ?1", [id])
        .map_err(|e| format!("delete memory: {e}"))?;
    log_ui_action(&conn, "delete_memory", &format!("deleted #{id}"), "1 removed");
    Ok(())
}

/// Nuke every memory and embedding. Returns the number removed.
#[tauri::command]
pub fn nuke_all(ext: tauri::State<'_, VecExtension>) -> Result<i64, String> {
    let conn = open_rw(&ext)?;
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM memories", [], |r| r.get(0))
        .map_err(|e| e.to_string())?;
    conn.execute("DELETE FROM vec_memories", [])
        .map_err(|e| format!("nuke vectors: {e}"))?;
    conn.execute("DELETE FROM memories", [])
        .map_err(|e| format!("nuke memories: {e}"))?;
    log_ui_action(&conn, "nuke_all", "NUKE global memory", &format!("{count} removed"));
    Ok(count)
}

#[tauri::command]
pub fn add_blacklist_term(
    ext: tauri::State<'_, VecExtension>,
    term: String,
) -> Result<(), String> {
    let term = term.trim().to_string();
    if term.is_empty() {
        return Err("term is empty".into());
    }
    let conn = open_rw(&ext)?;
    conn.execute("INSERT OR IGNORE INTO blacklist (term) VALUES (?1)", [&term])
        .map_err(|e| e.to_string())?;
    log_ui_action(&conn, "blacklist_add", &format!("add term '{term}'"), "ok");
    Ok(())
}

#[tauri::command]
pub fn remove_blacklist_term(
    ext: tauri::State<'_, VecExtension>,
    term: String,
) -> Result<(), String> {
    let conn = open_rw(&ext)?;
    conn.execute("DELETE FROM blacklist WHERE term = ?1", [&term])
        .map_err(|e| e.to_string())?;
    log_ui_action(&conn, "blacklist_remove", &format!("remove term '{term}'"), "ok");
    Ok(())
}

/// Record a dashboard-initiated action in the shared activity log so the feed
/// reflects manual management too. Best-effort: errors are ignored.
fn log_ui_action(conn: &Connection, tool: &str, detail: &str, result: &str) {
    let _ = conn.execute(
        "INSERT INTO activity_log (tool, project_tag, detail, result)
         VALUES (?1, 'ui', ?2, ?3)",
        rusqlite::params![tool, detail, result],
    );
}
