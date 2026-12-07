//! How a connection to `bridge.sqlite3` is opened: what Python's `sqlite3.connect(str(path))` gives, spelled out.
//!
//! * the parent directory is created (`Path(path).parent.mkdir(parents=True, exist_ok=True)`) unless the path is
//!   `:memory:`;
//! * the file name is a plain path, never a `file:` URI (Python's `uri=False`; rusqlite's default flags would read one);
//! * `busy_timeout` 5000 ms (Python's `timeout=5.0`), set here because the bridge opens two connections to the
//!   same file (the store and the watchers) and they can block each other;
//! * `foreign_keys` OFF: Python's default, and the bundled SQLite is built with it **on**. The schema has no foreign
//!   keys, but a table the Python side adds later might, and the two sides must not differ;
//! * `journal_mode` DELETE, which is also the default: no WAL, because the file is shared with a possible switch
//!   back to the Python bridge, which must find it as it left it.
//!
//! Python's module opens a transaction implicitly before `INSERT`/`UPDATE`/`DELETE`/`REPLACE` (not before `SELECT`
//! or DDL) and the store calls `commit()` after each method. Here every method that writes does so inside one
//! explicit transaction ([`write`]), begun where Python's implicit `BEGIN` would come and committed where Python
//! commits.

use std::path::Path;
use std::time::Duration;

use rusqlite::{Connection, OpenFlags, Transaction};

use crate::error::StoreError;

/// The `busy_timeout` of Python's `sqlite3.connect`.
pub const BUSY_TIMEOUT: Duration = Duration::from_millis(5000);

/// Opens `path` (or `:memory:`) like Python does and sets the pragmas explicitly.
///
/// # Errors
/// The directory cannot be made, or SQLite refuses the file.
pub fn open(path: &Path) -> Result<Connection, StoreError> {
    let memory = path.as_os_str() == ":memory:";
    if !memory
        && let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::create_dir_all(parent)?;
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE
        | OpenFlags::SQLITE_OPEN_CREATE
        | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)?;
    conn.busy_timeout(BUSY_TIMEOUT)?;
    conn.pragma_update(None, "foreign_keys", "OFF")?;
    conn.query_row("PRAGMA journal_mode=DELETE", [], |_| Ok(()))?;
    Ok(conn)
}

/// Runs `f` in one transaction and commits: Python's implicit `BEGIN` at the first write and `commit()` after the
/// method. An error rolls back (Python's connection would keep the transaction open until the next commit; no caller
/// relies on that).
///
/// # Errors
/// What `f` returns, or a failed `BEGIN` or `COMMIT`.
pub fn write<T>(
    conn: &mut Connection,
    f: impl FnOnce(&Transaction<'_>) -> Result<T, StoreError>,
) -> Result<T, StoreError> {
    let tx = conn.transaction()?;
    let out = f(&tx)?;
    tx.commit()?;
    Ok(out)
}
