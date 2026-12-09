//! The store: `src/assistant_bridge/store.py`. Conversations, the run log, settings, the social-text hashes, the
//! owner's message ids, the poll offset, and the two `watch_state` reads (S9b: the writes are not ported).
//!
//! The DDL is Python's text, verbatim, and so is the order of the `ALTER`s. Ids go through a [`ColumnCodec`]
//! (design 19.7), so nothing here looks inside a `ConvKey`.
//!
//! Every method takes the connection's mutex for its whole duration and never `.await`s (callers use
//! `spawn_blocking`). Transactions, as Python commits:
//!
//! | method | statements, one transaction |
//! |---|---|
//! | `open` | DDL and `ALTER`s in autocommit (Python: `executescript`, `execute`, then a no-op `commit`) |
//! | `get_or_create` | `INSERT` (only when missing) |
//! | `reset_session` | `get_or_create`, then one `UPDATE` |
//! | `mark_started`, `set_skills`, `set_model`, `set_social` | one `UPDATE` (the last three after `get_or_create`) |
//! | `add_owner_message` | `INSERT OR REPLACE` and `DELETE` together |
//! | `add_social_message` | the text hash `INSERT` and the message `INSERT` are two transactions |
//! | `record_run` | one `INSERT` |
//! | `set_setting` | one `INSERT .. ON CONFLICT` or one `DELETE` |
//! | `move_settings` | two transactions per moved key |
//! | `set_offset` | one `INSERT .. ON CONFLICT` |
//! | reads | none |

use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use channel::{ColumnCodec, ConvKey, MessageId};
use channel_telegram::channel::OffsetStore;
use pyjson::{Dict, DumpOptions, LoadErrorKind, Value};
use rusqlite::{Connection, OptionalExtension, params};
use sha2::{Digest, Sha256};

use crate::clock::{self, Clock, SystemClock};
use crate::db;
use crate::error::StoreError;

/// `_SCHEMA`, verbatim (the leading newline is Python's).
pub const SCHEMA: &str = r"
CREATE TABLE IF NOT EXISTS conversations (
    profile    TEXT    NOT NULL,
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL DEFAULT 0,
    session_id TEXT    NOT NULL,
    started    INTEGER NOT NULL DEFAULT 0,
    title      TEXT,
    model      TEXT,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (profile, chat_id, thread_id)
);
CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    profile        TEXT    NOT NULL,
    chat_id        INTEGER NOT NULL,
    thread_id      INTEGER NOT NULL,
    session_id     TEXT    NOT NULL,
    started_at     TEXT    NOT NULL,
    finished_at    TEXT    NOT NULL,
    ok             INTEGER NOT NULL,
    cost_usd       REAL,
    duration_ms    INTEGER,
    error          TEXT,
    prompt_preview TEXT
);
CREATE TABLE IF NOT EXISTS watch_state (
    profile TEXT NOT NULL,
    name    TEXT NOT NULL,
    state   TEXT NOT NULL,
    PRIMARY KEY (profile, name)
);
CREATE TABLE IF NOT EXISTS social_messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS owner_messages (
    profile    TEXT    NOT NULL,
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (profile, chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS social_texts (hash TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (
    profile TEXT NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (profile, key)
);
CREATE TABLE IF NOT EXISTS offsets (
    profile TEXT PRIMARY KEY,
    next_update_id INTEGER NOT NULL
);
";

/// `MIN_SOCIAL_TEXT`: shorter texts ("Done.") would match ordinary messages.
pub const MIN_SOCIAL_TEXT: usize = 20;

/// `text_hash(text)`: sha256 of the text with its whitespace collapsed to single spaces.
#[must_use]
pub fn text_hash(text: &str) -> String {
    hex(&Sha256::digest(
        pytext::strs::split(text).join(" ").as_bytes(),
    ))
}

/// `text_hash` of a `str` that may hold lone surrogates (`encode("utf-8", "replace")` writes `?` for each).
#[must_use]
pub fn text_hash_py(text: &pyjson::PyStr) -> String {
    let mut words: Vec<Vec<u8>> = Vec::new();
    let mut cur: Vec<u8> = Vec::new();
    for cp in text.code_points() {
        if pytext::chars::isspace(cp) {
            if !cur.is_empty() {
                words.push(std::mem::take(&mut cur));
            }
            continue;
        }
        match char::from_u32(cp) {
            Some(c) => {
                let mut b = [0u8; 4];
                cur.extend_from_slice(c.encode_utf8(&mut b).as_bytes());
            }
            None => cur.push(b'?'),
        }
    }
    if !cur.is_empty() {
        words.push(cur);
    }
    hex(&Sha256::digest(words.join(&b' ')))
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// A conversation (`Conversation`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Conversation {
    /// The profile.
    pub profile: String,
    /// Where it is.
    pub key: ConvKey,
    /// The Claude session.
    pub session_id: String,
    /// Whether claude has started the session.
    pub started: bool,
    /// The topic title.
    pub title: Option<String>,
    /// The model.
    pub model: Option<String>,
    /// `/social` mode: runs here read Instagram/Threads, without web tools, until `/new`.
    pub social: bool,
}

/// `RunStats`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RunStats {
    /// Runs.
    pub runs: i64,
    /// Failed runs.
    pub failed: i64,
    /// Total cost.
    pub cost_usd: f64,
}

/// The facts of a run (`record_run`'s keyword arguments).
#[derive(Debug, Clone)]
pub struct RunRecord<'a> {
    /// When it started (the text the caller took).
    pub started_at: &'a str,
    /// Whether it succeeded.
    pub ok: bool,
    /// Cost.
    pub cost_usd: Option<f64>,
    /// Duration.
    pub duration_ms: Option<i64>,
    /// The error text.
    pub error: Option<&'a str>,
    /// The prompt; the first 200 characters are kept.
    pub prompt: &'a str,
}

/// The store.
pub struct Store {
    conn: Mutex<Connection>,
    codec: Arc<dyn ColumnCodec>,
    clock: Arc<dyn Clock>,
}

impl Store {
    /// `Store(path)`.
    ///
    /// # Errors
    /// The file cannot be opened or the schema cannot be applied.
    pub fn open(path: &Path, codec: Arc<dyn ColumnCodec>) -> Result<Self, StoreError> {
        Self::open_with_clock(path, codec, Arc::new(SystemClock))
    }

    /// [`Store::open`] with a clock.
    ///
    /// # Errors
    /// As [`Store::open`].
    pub fn open_with_clock(
        path: &Path,
        codec: Arc<dyn ColumnCodec>,
        clock: Arc<dyn Clock>,
    ) -> Result<Self, StoreError> {
        let conn = db::open(path)?;
        conn.execute_batch(SCHEMA)?;
        let mut have: Vec<String> = Vec::new();
        {
            let mut st = conn.prepare("PRAGMA table_info(conversations)")?;
            let rows = st.query_map([], |r| r.get::<_, String>(1))?;
            for r in rows {
                have.push(r?);
            }
        }
        if !have.iter().any(|c| c == "social") {
            // databases created by older versions
            conn.execute(
                "ALTER TABLE conversations ADD COLUMN social INTEGER NOT NULL DEFAULT 0",
                [],
            )?;
        }
        if !have.iter().any(|c| c == "skills") {
            conn.execute("ALTER TABLE conversations ADD COLUMN skills TEXT", [])?;
        }
        Ok(Self {
            conn: Mutex::new(conn),
            codec,
            clock,
        })
    }

    fn c(&self) -> MutexGuard<'_, Connection> {
        self.conn.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn now_iso(&self) -> String {
        clock::iso(self.clock.now())
    }

    fn cols(&self, key: &ConvKey) -> (i64, i64) {
        self.codec.conv_to_columns(key)
    }

    fn conv_row(
        &self,
        profile: &str,
        chat: i64,
        thread: i64,
        conn: &Connection,
    ) -> Result<Option<Conversation>, StoreError> {
        let row = conn
            .query_row(
                "SELECT profile, chat_id, thread_id, session_id, started, title, model, social FROM conversations \
                 WHERE profile=? AND chat_id=? AND thread_id=?",
                params![profile, chat, thread],
                |r| {
                    Ok(Conversation {
                        profile: r.get(0)?,
                        key: self.codec.conv_from_columns(r.get(1)?, r.get(2)?),
                        session_id: r.get(3)?,
                        started: r.get::<_, i64>(4)? != 0,
                        title: r.get(5)?,
                        model: r.get(6)?,
                        social: r.get::<_, i64>(7)? != 0,
                    })
                },
            )
            .optional()?;
        Ok(row)
    }

    /// `get_conversation`.
    ///
    /// # Errors
    /// SQLite.
    pub fn get_conversation(
        &self,
        profile: &str,
        key: &ConvKey,
    ) -> Result<Option<Conversation>, StoreError> {
        let (chat, thread) = self.cols(key);
        self.conv_row(profile, chat, thread, &self.c())
    }

    fn get_or_create_in(
        &self,
        conn: &mut Connection,
        profile: &str,
        key: &ConvKey,
        title: Option<&str>,
    ) -> Result<Conversation, StoreError> {
        let (chat, thread) = self.cols(key);
        if let Some(c) = self.conv_row(profile, chat, thread, conn)? {
            return Ok(c);
        }
        let ts = self.now_iso();
        let session = clock::uuid4()?;
        db::write(conn, |tx| {
            tx.execute(
                "INSERT INTO conversations (profile, chat_id, thread_id, session_id, started, title, created_at, updated_at)\
                 \x20VALUES (?, ?, ?, ?, 0, ?, ?, ?)",
                params![profile, chat, thread, session, title, ts, ts],
            )?;
            Ok(())
        })?;
        self.conv_row(profile, chat, thread, conn)?
            .ok_or(StoreError::Sqlite(rusqlite::Error::QueryReturnedNoRows))
    }

    /// `get_or_create`.
    ///
    /// # Errors
    /// SQLite.
    pub fn get_or_create(
        &self,
        profile: &str,
        key: &ConvKey,
        title: Option<&str>,
    ) -> Result<Conversation, StoreError> {
        self.get_or_create_in(&mut self.c(), profile, key, title)
    }

    /// `reset_session`: a fresh Claude session (keeps title and model); social mode ends too.
    ///
    /// # Errors
    /// SQLite.
    pub fn reset_session(&self, profile: &str, key: &ConvKey) -> Result<Conversation, StoreError> {
        let mut conn = self.c();
        self.get_or_create_in(&mut conn, profile, key, None)?;
        let (chat, thread) = self.cols(key);
        let (session, ts) = (clock::uuid4()?, self.now_iso());
        db::write(&mut conn, |tx| {
            tx.execute(
                "UPDATE conversations SET session_id=?, started=0, social=0, skills=NULL, updated_at=?\
                 \x20WHERE profile=? AND chat_id=? AND thread_id=?",
                params![session, ts, profile, chat, thread],
            )?;
            Ok(())
        })?;
        self.conv_row(profile, chat, thread, &conn)?
            .ok_or(StoreError::Sqlite(rusqlite::Error::QueryReturnedNoRows))
    }

    /// `mark_started`.
    ///
    /// # Errors
    /// SQLite.
    pub fn mark_started(
        &self,
        profile: &str,
        key: &ConvKey,
        session_id: &str,
    ) -> Result<(), StoreError> {
        let (chat, thread) = self.cols(key);
        let ts = self.now_iso();
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE conversations SET started=1, updated_at=?\
                 \x20WHERE profile=? AND chat_id=? AND thread_id=? AND session_id=?",
                params![ts, profile, chat, thread, session_id],
            )?;
            Ok(())
        })
    }

    /// `skills`: the skills this session was last told of; `None`: never, or the text is not JSON (`ValueError` is
    /// caught in Python) or not an object.
    ///
    /// # Errors
    /// SQLite, and a JSON nesting too deep (Python's `RecursionError` is not caught either).
    pub fn skills(&self, conv: &Conversation) -> Result<Option<Dict>, StoreError> {
        let (chat, thread) = self.cols(&conv.key);
        let text: Option<Option<String>> = self
            .c()
            .query_row(
                "SELECT skills FROM conversations WHERE profile=? AND chat_id=? AND thread_id=? AND session_id=?",
                params![conv.profile, chat, thread, conv.session_id],
                |r| r.get(0),
            )
            .optional()?;
        let Some(Some(text)) = text.filter(|t| t.as_deref().is_some_and(|s| !s.is_empty())) else {
            return Ok(None);
        };
        match pyjson::loads(&text) {
            Ok(Value::Dict(ref d)) => Ok(Some(d.clone())),
            Ok(_) => Ok(None),
            Err(e) if e.kind == LoadErrorKind::Recursion => Err(e.into()),
            Err(_) => Ok(None),
        }
    }

    /// `set_skills`: `json.dumps(skills)`.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn set_skills(&self, conv: &Conversation, skills: &Dict) -> Result<(), StoreError> {
        let text = pyjson::dumps(&Value::Dict(skills.clone()), &DumpOptions::default())?;
        let (chat, thread) = self.cols(&conv.key);
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE conversations SET skills=? WHERE profile=? AND chat_id=? AND thread_id=? AND session_id=?",
                params![text, conv.profile, chat, thread, conv.session_id],
            )?;
            Ok(())
        })
    }

    /// `set_model`.
    ///
    /// # Errors
    /// SQLite.
    pub fn set_model(
        &self,
        profile: &str,
        key: &ConvKey,
        model: Option<&str>,
    ) -> Result<(), StoreError> {
        let mut conn = self.c();
        self.get_or_create_in(&mut conn, profile, key, None)?;
        let (chat, thread) = self.cols(key);
        let ts = self.now_iso();
        db::write(&mut conn, |tx| {
            tx.execute(
                "UPDATE conversations SET model=?, updated_at=? WHERE profile=? AND chat_id=? AND thread_id=?",
                params![model, ts, profile, chat, thread],
            )?;
            Ok(())
        })
    }

    /// `set_social`: only the owner's `/social` sets this; only a fresh session clears it.
    ///
    /// # Errors
    /// SQLite.
    pub fn set_social(&self, profile: &str, key: &ConvKey) -> Result<(), StoreError> {
        let mut conn = self.c();
        self.get_or_create_in(&mut conn, profile, key, None)?;
        let (chat, thread) = self.cols(key);
        let ts = self.now_iso();
        db::write(&mut conn, |tx| {
            tx.execute(
                "UPDATE conversations SET social=1, updated_at=? WHERE profile=? AND chat_id=? AND thread_id=?",
                params![ts, profile, chat, thread],
            )?;
            Ok(())
        })
    }

    /// `add_owner_message`: what Ampi may react to; the newest `keep` (Python's default is 500) are kept.
    ///
    /// # Errors
    /// SQLite.
    pub fn add_owner_message(
        &self,
        profile: &str,
        key: &ConvKey,
        id: &MessageId,
        keep: i64,
    ) -> Result<(), StoreError> {
        let (chat, thread) = self.cols(key);
        let mid = self.codec.message_to_column(id);
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT OR REPLACE INTO owner_messages VALUES (?, ?, ?, ?)",
                params![profile, chat, thread, mid],
            )?;
            tx.execute(
                "DELETE FROM owner_messages WHERE profile=? AND chat_id=? AND thread_id=? AND message_id NOT IN (SELECT \
                 message_id FROM owner_messages WHERE profile=? AND chat_id=? AND thread_id=? ORDER BY message_id DESC \
                 LIMIT ?)",
                params![profile, chat, thread, profile, chat, thread, keep],
            )?;
            Ok(())
        })
    }

    /// `is_owner_message`.
    ///
    /// # Errors
    /// SQLite.
    pub fn is_owner_message(
        &self,
        profile: &str,
        key: &ConvKey,
        id: &MessageId,
    ) -> Result<bool, StoreError> {
        let (chat, thread) = self.cols(key);
        let mid = self.codec.message_to_column(id);
        Ok(self
            .c()
            .query_row(
                "SELECT 1 FROM owner_messages WHERE profile=? AND chat_id=? AND thread_id=? AND message_id=?",
                params![profile, chat, thread, mid],
                |_| Ok(()),
            )
            .optional()?
            .is_some())
    }

    /// `add_social_message`: a message Ampi sent that carries Instagram/Threads text. Only a hash of the text is kept.
    /// The two inserts are two transactions, as in Python.
    ///
    /// # Errors
    /// SQLite.
    pub fn add_social_message(
        &self,
        chat: &ConvKey,
        id: Option<&MessageId>,
        text: Option<&str>,
    ) -> Result<(), StoreError> {
        let (chat_col, _) = self.cols(chat);
        let mut conn = self.c();
        if let Some(t) = text
            && pytext::strs::strip(t).chars().count() >= MIN_SOCIAL_TEXT
        {
            let h = text_hash(t);
            db::write(&mut conn, |tx| {
                tx.execute("INSERT OR IGNORE INTO social_texts VALUES (?)", params![h])?;
                Ok(())
            })?;
        }
        if let Some(id) = id {
            let mid = self.codec.message_to_column(id);
            db::write(&mut conn, |tx| {
                tx.execute(
                    "INSERT OR IGNORE INTO social_messages VALUES (?, ?)",
                    params![chat_col, mid],
                )?;
                Ok(())
            })?;
        }
        Ok(())
    }

    /// `is_social_text`.
    ///
    /// # Errors
    /// SQLite.
    pub fn is_social_text(&self, text: Option<&str>) -> Result<bool, StoreError> {
        let Some(t) = text.filter(|t| !t.is_empty()) else {
            return Ok(false);
        };
        if pytext::strs::strip(t).chars().count() < MIN_SOCIAL_TEXT {
            return Ok(false);
        }
        Ok(self
            .c()
            .query_row(
                "SELECT 1 FROM social_texts WHERE hash=?",
                params![text_hash(t)],
                |_| Ok(()),
            )
            .optional()?
            .is_some())
    }

    /// `is_social_message`: a message of `None` is never one.
    ///
    /// # Errors
    /// SQLite.
    pub fn is_social_message(
        &self,
        chat: &ConvKey,
        id: Option<&MessageId>,
    ) -> Result<bool, StoreError> {
        let Some(id) = id else { return Ok(false) };
        let (chat_col, _) = self.cols(chat);
        let mid = self.codec.message_to_column(id);
        Ok(self
            .c()
            .query_row(
                "SELECT 1 FROM social_messages WHERE chat_id=? AND message_id=?",
                params![chat_col, mid],
                |_| Ok(()),
            )
            .optional()?
            .is_some())
    }

    /// `record_run`.
    ///
    /// # Errors
    /// SQLite.
    pub fn record_run(&self, conv: &Conversation, run: &RunRecord<'_>) -> Result<(), StoreError> {
        let (chat, thread) = self.cols(&conv.key);
        let finished = self.now_iso();
        let preview: String = run.prompt.chars().take(200).collect();
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT INTO runs (profile, chat_id, thread_id, session_id, started_at, finished_at, ok,\
                 \x20cost_usd, duration_ms, error, prompt_preview) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                params![
                    conv.profile,
                    chat,
                    thread,
                    conv.session_id,
                    run.started_at,
                    finished,
                    i64::from(run.ok),
                    run.cost_usd,
                    run.duration_ms,
                    run.error,
                    preview
                ],
            )?;
            Ok(())
        })
    }

    /// `run_stats`.
    ///
    /// # Errors
    /// SQLite.
    pub fn run_stats(&self, profile: &str, key: &ConvKey) -> Result<RunStats, StoreError> {
        let (chat, thread) = self.cols(key);
        Ok(self.c().query_row(
            "SELECT COUNT(*) AS n, COALESCE(SUM(1 - ok), 0) AS failed, COALESCE(SUM(cost_usd), 0) AS cost\
             \x20FROM runs WHERE profile=? AND chat_id=? AND thread_id=?",
            params![profile, chat, thread],
            |r| {
                Ok(RunStats {
                    runs: r.get(0)?,
                    failed: r.get(1)?,
                    cost_usd: r.get(2)?,
                })
            },
        )?)
    }

    /// `get_watch_state` (the only `watch_state` access that is ported: S9b).
    ///
    /// # Errors
    /// SQLite, or text that is not JSON (`json.loads` raises in Python too).
    pub fn get_watch_state(&self, profile: &str, name: &str) -> Result<Option<Value>, StoreError> {
        let text: Option<String> = self
            .c()
            .query_row(
                "SELECT state FROM watch_state WHERE profile=? AND name=?",
                params![profile, name],
                |r| r.get(0),
            )
            .optional()?;
        text.map(|t| pyjson::loads(&t).map_err(StoreError::from))
            .transpose()
    }

    /// `get_setting`.
    ///
    /// # Errors
    /// SQLite.
    pub fn get_setting(&self, profile: &str, key: &str) -> Result<Option<String>, StoreError> {
        Ok(self
            .c()
            .query_row(
                "SELECT value FROM settings WHERE profile=? AND key=?",
                params![profile, key],
                |r| r.get(0),
            )
            .optional()?)
    }

    fn set_setting_in(
        conn: &mut Connection,
        profile: &str,
        key: &str,
        value: Option<&str>,
    ) -> Result<(), StoreError> {
        db::write(conn, |tx| {
            match value {
                None => tx.execute(
                    "DELETE FROM settings WHERE profile=? AND key=?",
                    params![profile, key],
                )?,
                Some(v) => tx.execute(
                    "INSERT INTO settings (profile, key, value) VALUES (?, ?, ?) \
                     ON CONFLICT (profile, key) DO UPDATE SET value=excluded.value",
                    params![profile, key, v],
                )?,
            };
            Ok(())
        })
    }

    /// `set_setting`: `None` deletes.
    ///
    /// # Errors
    /// SQLite.
    pub fn set_setting(
        &self,
        profile: &str,
        key: &str,
        value: Option<&str>,
    ) -> Result<(), StoreError> {
        Self::set_setting_in(&mut self.c(), profile, key, value)
    }

    fn settings_in(
        conn: &Connection,
        profile: &str,
        prefix: &str,
    ) -> Result<Vec<(String, String)>, StoreError> {
        let n = i64::try_from(prefix.chars().count()).unwrap_or(i64::MAX);
        let mut st = conn
            .prepare("SELECT key, value FROM settings WHERE profile=? AND substr(key, 1, ?)=?")?;
        let rows = st.query_map(params![profile, n, prefix], |r| Ok((r.get(0)?, r.get(1)?)))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// `settings`: the pairs whose key starts with `prefix`, in the order SQLite returns them.
    ///
    /// # Errors
    /// SQLite.
    pub fn settings(
        &self,
        profile: &str,
        prefix: &str,
    ) -> Result<Vec<(String, String)>, StoreError> {
        Self::settings_in(&self.c(), profile, prefix)
    }

    /// `move_settings`: renames the keys that start with `prefix` to start with `to`.
    ///
    /// # Errors
    /// SQLite.
    pub fn move_settings(&self, profile: &str, prefix: &str, to: &str) -> Result<(), StoreError> {
        let mut conn = self.c();
        for (key, value) in Self::settings_in(&conn, profile, prefix)? {
            let rest: String = key.chars().skip(prefix.chars().count()).collect();
            Self::set_setting_in(&mut conn, profile, &format!("{to}{rest}"), Some(&value))?;
            Self::set_setting_in(&mut conn, profile, &key, None)?;
        }
        Ok(())
    }

    /// `get_offset`.
    ///
    /// # Errors
    /// SQLite.
    pub fn get_offset(&self, profile: &str) -> Result<Option<i64>, StoreError> {
        Ok(self
            .c()
            .query_row(
                "SELECT next_update_id FROM offsets WHERE profile=?",
                params![profile],
                |r| r.get(0),
            )
            .optional()?)
    }

    /// `set_offset`.
    ///
    /// # Errors
    /// SQLite.
    pub fn set_offset(&self, profile: &str, next_update_id: i64) -> Result<(), StoreError> {
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT INTO offsets (profile, next_update_id) VALUES (?, ?)\
                 \x20ON CONFLICT(profile) DO UPDATE SET next_update_id=excluded.next_update_id",
                params![profile, next_update_id],
            )?;
            Ok(())
        })
    }

    /// Runs `f` on the connection (tests and the example program).
    ///
    /// # Errors
    /// What `f` returns.
    pub fn with_connection<T>(
        &self,
        f: impl FnOnce(&mut Connection) -> Result<T, StoreError>,
    ) -> Result<T, StoreError> {
        f(&mut self.c())
    }
}

/// The poll offset of one profile, for the Telegram channel (`OffsetStore`, design 19.7). A failed read is logged
/// and reads as "no offset" (the trait cannot carry the error); a failed save ends the poller, as in Python.
pub struct ProfileOffsets {
    store: Arc<Store>,
    profile: String,
}

impl ProfileOffsets {
    /// The offset of `profile` in `store`.
    #[must_use]
    pub fn new(store: Arc<Store>, profile: impl Into<String>) -> Self {
        Self {
            store,
            profile: profile.into(),
        }
    }
}

impl OffsetStore for ProfileOffsets {
    fn get(&self) -> Option<i64> {
        match self.store.get_offset(&self.profile) {
            Ok(v) => v,
            Err(e) => {
                log::error!("[{}] reading the poll offset failed: {e}", self.profile);
                None
            }
        }
    }

    fn set(&self, offset: i64) -> Result<(), String> {
        self.store
            .set_offset(&self.profile, offset)
            .map_err(|e| e.to_string())
    }
}
