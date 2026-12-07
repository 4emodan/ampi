//! The watcher engine's own state in the bridge database: `src/assistant_bridge/watch/db.py` (`WatchDB`).
//! Trigger memory, the item queue, runs, parked runs, builder sessions. It opens its own connection to the same
//! file as the [`Store`](crate::store::Store), as Python does.
//!
//! JSON columns: `state` (triggers) is `json.dumps(state)` (ASCII-escaped); `item` and `ctx` are
//! `json.dumps(.., ensure_ascii=False)`.
//!
//! Transactions, as Python commits (every write method is one transaction, begun at its first write):
//!
//! | method | statements |
//! |---|---|
//! | `set_trigger_state`, `start_run`, `update_run`, `park`, `unpark`, `set_builder`, `builder_started` | one write |
//! | `enqueue` | the optional `UPDATE` and every `INSERT` together |
//! | `next_item` | the expiring `UPDATE`, the `SELECT`, then the commit |
//! | `set_item`, `requeue` | one `UPDATE` |
//! | `disown` | one `UPDATE`, only when the item has a truthy `owner` |
//! | `prune` | two `DELETE`s together |
//! | `recover`, `item`, counts, `run`, `runs`, `today`, `failed_streak`, `parked`, `builder` | reads, none |

use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use channel::{ColumnCodec, ConvKey};
use jiff::{SignedDuration, Timestamp};
use pyjson::{DumpOptions, Value};
use rusqlite::{Connection, OptionalExtension, Row, params};

use crate::clock::{self, Clock, SystemClock};
use crate::db;
use crate::error::StoreError;

/// `SCHEMA`, verbatim (the leading newline is Python's).
pub const SCHEMA: &str = r"
CREATE TABLE IF NOT EXISTS wt_triggers (
    profile TEXT NOT NULL, name TEXT NOT NULL, ident TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL,
    PRIMARY KEY (profile, name, ident)
);
CREATE TABLE IF NOT EXISTS wt_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL, name TEXT NOT NULL, ident TEXT NOT NULL, trigger TEXT NOT NULL,
    item TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL, expires TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, not_before TEXT, run_id TEXT
);
CREATE INDEX IF NOT EXISTS wt_items_queue ON wt_items (profile, name, status);
CREATE TABLE IF NOT EXISTS wt_runs (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, name TEXT NOT NULL, hash TEXT NOT NULL, item_id INTEGER,
    trigger TEXT NOT NULL, started TEXT NOT NULL, ended TEXT, status TEXT NOT NULL, steps_done INTEGER DEFAULT 0,
    llm_calls INTEGER DEFAULT 0, actions INTEGER DEFAULT 0, error TEXT, summary TEXT, test INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS wt_runs_by_watcher ON wt_runs (profile, name, started);
CREATE TABLE IF NOT EXISTS wt_parked (
    run_id TEXT PRIMARY KEY, profile TEXT NOT NULL, name TEXT NOT NULL, step INTEGER NOT NULL,
    approval INTEGER NOT NULL, ctx TEXT NOT NULL, until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wt_builders (
    profile TEXT NOT NULL, name TEXT NOT NULL, session_id TEXT NOT NULL, started INTEGER NOT NULL DEFAULT 0,
    request TEXT NOT NULL, requester TEXT NOT NULL, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY (profile, name)
);
";

/// `FINAL`: run statuses that end a run.
pub const FINAL: [&str; 7] = [
    "ok",
    "stopped",
    "failed",
    "maybe",
    "skipped",
    "cancelled",
    "retrying",
];

/// A row of `wt_items`, the item text parsed.
#[derive(Debug, Clone, PartialEq)]
pub struct Item {
    /// `id` (AUTOINCREMENT).
    pub id: i64,
    /// Profile.
    pub profile: String,
    /// Watcher.
    pub name: String,
    /// Trigger identity.
    pub ident: String,
    /// Trigger type.
    pub trigger: String,
    /// The item, as `json.loads` reads it.
    pub item: Value,
    /// `queued`, `running`, `parked`, `done`, `failed`, `expired`.
    pub status: String,
    /// Created.
    pub created: String,
    /// Expires.
    pub expires: String,
    /// Retry attempts.
    pub attempts: i64,
    /// Not before (a retry).
    pub not_before: Option<String>,
    /// The run that took it.
    pub run_id: Option<String>,
}

/// A row of `wt_items` with the item as it is stored (what `recover` returns).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ItemRow {
    /// `id`.
    pub id: i64,
    /// Profile.
    pub profile: String,
    /// Watcher.
    pub name: String,
    /// Trigger identity.
    pub ident: String,
    /// Trigger type.
    pub trigger: String,
    /// The JSON text.
    pub item: String,
    /// Status.
    pub status: String,
    /// Created.
    pub created: String,
    /// Expires.
    pub expires: String,
    /// Attempts.
    pub attempts: i64,
    /// Not before.
    pub not_before: Option<String>,
    /// Run.
    pub run_id: Option<String>,
}

fn item_row(r: &Row<'_>) -> rusqlite::Result<ItemRow> {
    Ok(ItemRow {
        id: r.get("id")?,
        profile: r.get("profile")?,
        name: r.get("name")?,
        ident: r.get("ident")?,
        trigger: r.get("trigger")?,
        item: r.get("item")?,
        status: r.get("status")?,
        created: r.get("created")?,
        expires: r.get("expires")?,
        attempts: r.get("attempts")?,
        not_before: r.get("not_before")?,
        run_id: r.get("run_id")?,
    })
}

fn parse_item(row: ItemRow) -> Result<Item, StoreError> {
    Ok(Item {
        item: pyjson::loads(&row.item)?,
        id: row.id,
        profile: row.profile,
        name: row.name,
        ident: row.ident,
        trigger: row.trigger,
        status: row.status,
        created: row.created,
        expires: row.expires,
        attempts: row.attempts,
        not_before: row.not_before,
        run_id: row.run_id,
    })
}

/// A row of `wt_runs`.
#[derive(Debug, Clone, PartialEq)]
pub struct Run {
    /// `YYYYMMDD-HHMMSS-xxxxxx`.
    pub id: String,
    /// Profile.
    pub profile: String,
    /// Watcher.
    pub name: String,
    /// The spec hash.
    pub hash: String,
    /// The item it works on.
    pub item_id: Option<i64>,
    /// Trigger type.
    pub trigger: String,
    /// Started.
    pub started: String,
    /// Ended.
    pub ended: Option<String>,
    /// Status.
    pub status: String,
    /// Steps done.
    pub steps_done: Option<i64>,
    /// LLM calls.
    pub llm_calls: Option<i64>,
    /// Actions.
    pub actions: Option<i64>,
    /// Error.
    pub error: Option<String>,
    /// Summary.
    pub summary: Option<String>,
    /// 1 for a test run.
    pub test: Option<i64>,
}

fn run_row(r: &Row<'_>) -> rusqlite::Result<Run> {
    Ok(Run {
        id: r.get("id")?,
        profile: r.get("profile")?,
        name: r.get("name")?,
        hash: r.get("hash")?,
        item_id: r.get("item_id")?,
        trigger: r.get("trigger")?,
        started: r.get("started")?,
        ended: r.get("ended")?,
        status: r.get("status")?,
        steps_done: r.get("steps_done")?,
        llm_calls: r.get("llm_calls")?,
        actions: r.get("actions")?,
        error: r.get("error")?,
        summary: r.get("summary")?,
        test: r.get("test")?,
    })
}

/// The fields `update_run(run_id, **fields)` is called with. A field that is `None` is left alone; `Some(None)` on
/// a text field writes NULL (`error=None`).
#[derive(Debug, Clone, Default)]
pub struct RunUpdate {
    /// `status`.
    pub status: Option<String>,
    /// `ended` (set by the call itself when `status` is final and this is not given).
    pub ended: Option<Option<String>>,
    /// `steps_done`.
    pub steps_done: Option<i64>,
    /// `llm_calls`.
    pub llm_calls: Option<i64>,
    /// `actions`.
    pub actions: Option<i64>,
    /// `error`.
    pub error: Option<Option<String>>,
    /// `summary`.
    pub summary: Option<Option<String>>,
}

/// `today()`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Today {
    /// Runs since 00:00 UTC (not tests).
    pub runs: i64,
    /// LLM calls.
    pub llm: i64,
    /// Actions.
    pub actions: i64,
    /// Failed runs.
    pub failed: i64,
}

/// A parked run (`parked()`).
#[derive(Debug, Clone, PartialEq)]
pub struct Parked {
    /// The run.
    pub run_id: String,
    /// Profile.
    pub profile: String,
    /// Watcher.
    pub name: String,
    /// The step it waits at.
    pub step: i64,
    /// The approval it waits for.
    pub approval: i64,
    /// Its context.
    pub ctx: Value,
    /// Until when.
    pub until: String,
}

/// A builder session (`builder()`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Builder {
    /// Profile.
    pub profile: String,
    /// Watcher.
    pub name: String,
    /// The Claude session.
    pub session_id: String,
    /// Whether it has started.
    pub started: i64,
    /// The request text.
    pub request: String,
    /// Who asked.
    pub requester: String,
    /// Where the conversation is.
    pub conv: ConvKey,
    /// Created.
    pub created: String,
}

/// The watcher database.
pub struct WatchDb {
    conn: Mutex<Connection>,
    codec: Arc<dyn ColumnCodec>,
    clock: Arc<dyn Clock>,
}

impl WatchDb {
    /// `WatchDB(path)`.
    ///
    /// # Errors
    /// The file cannot be opened or the schema cannot be applied.
    pub fn open(path: &Path, codec: Arc<dyn ColumnCodec>) -> Result<Self, StoreError> {
        Self::open_with_clock(path, codec, Arc::new(SystemClock))
    }

    /// [`WatchDb::open`] with a clock.
    ///
    /// # Errors
    /// As [`WatchDb::open`].
    pub fn open_with_clock(
        path: &Path,
        codec: Arc<dyn ColumnCodec>,
        clock: Arc<dyn Clock>,
    ) -> Result<Self, StoreError> {
        let conn = db::open(path)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
            codec,
            clock,
        })
    }

    fn c(&self) -> MutexGuard<'_, Connection> {
        self.conn.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn now(&self) -> Timestamp {
        self.clock.now()
    }

    fn after(&self, t: Timestamp, d: SignedDuration) -> Result<Timestamp, StoreError> {
        clock::add(t, d).ok_or(StoreError::Time)
    }

    // --- trigger memory ----------------------------------------------------------------------------------------

    /// `trigger_state`.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn trigger_state(
        &self,
        profile: &str,
        name: &str,
        ident: &str,
    ) -> Result<Option<Value>, StoreError> {
        let text: Option<String> = self
            .c()
            .query_row(
                "SELECT state FROM wt_triggers WHERE profile=? AND name=? AND ident=?",
                params![profile, name, ident],
                |r| r.get(0),
            )
            .optional()?;
        text.map(|t| pyjson::loads(&t).map_err(StoreError::from))
            .transpose()
    }

    /// `set_trigger_state`: `json.dumps(state)`.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn set_trigger_state(
        &self,
        profile: &str,
        name: &str,
        ident: &str,
        state: &Value,
    ) -> Result<(), StoreError> {
        let text = pyjson::dumps(state, &DumpOptions::default())?;
        let at = clock::iso(self.now());
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT INTO wt_triggers (profile, name, ident, state, updated) VALUES (?, ?, ?, ?, ?)\
                 \x20ON CONFLICT(profile, name, ident) DO UPDATE SET state=excluded.state, updated=excluded.updated",
                params![profile, name, ident, text, at],
            )?;
            Ok(())
        })
    }

    // --- the queue ---------------------------------------------------------------------------------------------

    /// `enqueue`: returns the number of items queued. With `latest_only` the pending items of the trigger expire and
    /// only the newest of `items` is kept.
    ///
    /// # Errors
    /// SQLite or JSON.
    #[allow(clippy::too_many_arguments)] // the arguments of the Python method, one for one
    pub fn enqueue(
        &self,
        profile: &str,
        name: &str,
        ident: &str,
        trigger: &str,
        items: &[Value],
        ttl_minutes: f64,
        latest_only: bool,
    ) -> Result<usize, StoreError> {
        if items.is_empty() {
            return Ok(0);
        }
        let items = if latest_only {
            &items[items.len() - 1..]
        } else {
            items
        };
        let t = self.now();
        let ttl = clock::minutes(ttl_minutes).ok_or(StoreError::Time)?;
        let (created, expires) = (clock::iso(t), clock::iso(self.after(t, ttl)?));
        let mut texts = Vec::with_capacity(items.len());
        for item in items {
            texts.push(pyjson::dumps(item, &DumpOptions::no_ascii())?);
        }
        db::write(&mut self.c(), |tx| {
            if latest_only {
                tx.execute(
                    "UPDATE wt_items SET status='expired' WHERE profile=? AND name=? AND ident=? AND status='queued'",
                    params![profile, name, ident],
                )?;
            }
            for text in &texts {
                tx.execute(
                    "INSERT INTO wt_items (profile, name, ident, trigger, item, status, created, expires)\
                     \x20VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
                    params![profile, name, ident, trigger, text, created, expires],
                )?;
            }
            Ok(())
        })?;
        Ok(items.len())
    }

    /// `next_item`: expires what is due, then the oldest queued item that may run now.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn next_item(&self, profile: &str, name: &str) -> Result<Option<Item>, StoreError> {
        let t = clock::iso(self.now());
        let row = db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE wt_items SET status='expired' WHERE profile=? AND name=? AND status='queued' AND expires < ?",
                params![profile, name, t],
            )?;
            Ok(tx
                .query_row(
                    "SELECT * FROM wt_items WHERE profile=? AND name=? AND status='queued' AND (not_before IS NULL OR \
                     not_before <= ?) ORDER BY id LIMIT 1",
                    params![profile, name, t],
                    item_row,
                )
                .optional()?)
        })?;
        row.map(parse_item).transpose()
    }

    /// `busy_count`: items queued, running or waiting for the owner.
    ///
    /// # Errors
    /// SQLite.
    pub fn busy_count(&self, profile: &str, name: &str) -> Result<i64, StoreError> {
        Ok(self.c().query_row(
            "SELECT COUNT(*) FROM wt_items WHERE profile=? AND name=? AND status IN ('queued', 'running', 'parked')",
            params![profile, name],
            |r| r.get(0),
        )?)
    }

    /// `queued_count`.
    ///
    /// # Errors
    /// SQLite.
    pub fn queued_count(&self, profile: &str, name: &str) -> Result<i64, StoreError> {
        Ok(self.c().query_row(
            "SELECT COUNT(*) FROM wt_items WHERE profile=? AND name=? AND status='queued'",
            params![profile, name],
            |r| r.get(0),
        )?)
    }

    /// `set_item(item_id, status, run_id)`: `run_id` `None` keeps the old one.
    ///
    /// # Errors
    /// SQLite.
    pub fn set_item(
        &self,
        item_id: i64,
        status: &str,
        run_id: Option<&str>,
    ) -> Result<(), StoreError> {
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE wt_items SET status=?, run_id=COALESCE(?, run_id) WHERE id=?",
                params![status, run_id, item_id],
            )?;
            Ok(())
        })
    }

    /// `set_item(item_id, "queued", retry_at=...)`: back in the queue, one attempt more, not before `retry_at`.
    ///
    /// # Errors
    /// SQLite.
    pub fn retry_item(&self, item_id: i64, retry_at: Timestamp) -> Result<(), StoreError> {
        let at = clock::iso(retry_at);
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE wt_items SET status='queued', attempts=attempts+1, not_before=? WHERE id=?",
                params![at, item_id],
            )?;
            Ok(())
        })
    }

    /// `item`.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn item(&self, item_id: i64) -> Result<Option<Item>, StoreError> {
        let row = self
            .c()
            .query_row(
                "SELECT * FROM wt_items WHERE id=?",
                params![item_id],
                item_row,
            )
            .optional()?;
        row.map(parse_item).transpose()
    }

    /// `disown`: the item no longer counts as the owner's.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn disown(&self, item_id: i64) -> Result<(), StoreError> {
        let Some(row) = self.item(item_id)? else {
            return Ok(());
        };
        let Value::Dict(d) = &row.item else {
            return Ok(());
        };
        let mut d = d.clone();
        if !d
            .get(&pyjson::PyStr::from("owner"))
            .is_some_and(watch_spec::py::truthy)
        {
            return Ok(());
        }
        d.insert(pyjson::PyStr::from("owner"), Value::Bool(false));
        let text = pyjson::dumps(&Value::Dict(d), &DumpOptions::no_ascii())?;
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE wt_items SET item=? WHERE id=?",
                params![text, item_id],
            )?;
            Ok(())
        })
    }

    /// `requeue`.
    ///
    /// # Errors
    /// SQLite.
    pub fn requeue(&self, item_id: i64) -> Result<(), StoreError> {
        let expires = clock::iso(self.after(self.now(), SignedDuration::from_hours(1))?);
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE wt_items SET status='queued', not_before=NULL, expires=? WHERE id=?",
                params![expires, item_id],
            )?;
            Ok(())
        })
    }

    /// `recover`: after a restart, the items that were running (the item text as stored).
    ///
    /// # Errors
    /// SQLite.
    pub fn recover(&self) -> Result<Vec<ItemRow>, StoreError> {
        let conn = self.c();
        let mut st = conn.prepare("SELECT * FROM wt_items WHERE status='running'")?;
        let rows = st.query_map([], item_row)?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// `prune(days)` (Python's default is 365): old runs, and finished items older than 30 days.
    ///
    /// # Errors
    /// SQLite.
    pub fn prune(&self, days: i64) -> Result<(), StoreError> {
        let back = |d: i64| -> Result<String, StoreError> {
            let delta = SignedDuration::from_hours(d.checked_mul(24).ok_or(StoreError::Time)?);
            Ok(clock::iso(self.after(self.now(), -delta)?))
        };
        let (cutoff, items_cutoff) = (back(days)?, back(30)?);
        db::write(&mut self.c(), |tx| {
            tx.execute("DELETE FROM wt_runs WHERE started < ?", params![cutoff])?;
            tx.execute(
                "DELETE FROM wt_items WHERE created < ? AND status != 'queued'",
                params![items_cutoff],
            )?;
            Ok(())
        })
    }

    // --- runs --------------------------------------------------------------------------------------------------

    /// `start_run`: returns the run id (`YYYYMMDD-HHMMSS-` and six random hex digits).
    ///
    /// # Errors
    /// SQLite, or no randomness.
    pub fn start_run(
        &self,
        profile: &str,
        name: &str,
        hash: &str,
        item_id: Option<i64>,
        trigger: &str,
        test: bool,
    ) -> Result<String, StoreError> {
        let hexed: String = clock::random16()?
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        let run_id = format!("{}{}", clock::run_id_prefix(self.now()), &hexed[..6]);
        let started = clock::iso(self.now());
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT INTO wt_runs (id, profile, name, hash, item_id, trigger, started, status, test)\
                 \x20VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)",
                params![run_id, profile, name, hash, item_id, trigger, started, i64::from(test)],
            )?;
            Ok(())
        })?;
        Ok(run_id)
    }

    /// `update_run`: a final status also sets `ended`, unless given.
    ///
    /// # Errors
    /// SQLite.
    pub fn update_run(&self, run_id: &str, fields: &RunUpdate) -> Result<(), StoreError> {
        let mut sets: Vec<&str> = Vec::new();
        let mut values: Vec<Box<dyn rusqlite::ToSql>> = Vec::new();
        if let Some(s) = &fields.status {
            sets.push("status=?");
            values.push(Box::new(s.clone()));
        }
        let ended = match (&fields.ended, &fields.status) {
            (Some(e), _) => Some(e.clone()),
            (None, Some(s)) if FINAL.contains(&s.as_str()) => Some(Some(clock::iso(self.now()))),
            _ => None,
        };
        if let Some(e) = ended {
            sets.push("ended=?");
            values.push(Box::new(e));
        }
        for (col, v) in [
            ("steps_done=?", fields.steps_done),
            ("llm_calls=?", fields.llm_calls),
            ("actions=?", fields.actions),
        ] {
            if let Some(v) = v {
                sets.push(col);
                values.push(Box::new(v));
            }
        }
        for (col, v) in [("error=?", &fields.error), ("summary=?", &fields.summary)] {
            if let Some(v) = v {
                sets.push(col);
                values.push(Box::new(v.clone()));
            }
        }
        if sets.is_empty() {
            return Ok(());
        }
        values.push(Box::new(run_id.to_owned()));
        let sql = format!("UPDATE wt_runs SET {} WHERE id=?", sets.join(", "));
        db::write(&mut self.c(), |tx| {
            tx.execute(
                &sql,
                rusqlite::params_from_iter(values.iter().map(AsRef::as_ref)),
            )?;
            Ok(())
        })
    }

    /// `run`.
    ///
    /// # Errors
    /// SQLite.
    pub fn run(&self, run_id: &str) -> Result<Option<Run>, StoreError> {
        Ok(self
            .c()
            .query_row("SELECT * FROM wt_runs WHERE id=?", params![run_id], run_row)
            .optional()?)
    }

    /// `runs(profile, name, limit)` (Python's default limit is 20), newest first.
    ///
    /// # Errors
    /// SQLite.
    pub fn runs(&self, profile: &str, name: &str, limit: i64) -> Result<Vec<Run>, StoreError> {
        let conn = self.c();
        let mut st = conn.prepare(
            "SELECT * FROM wt_runs WHERE profile=? AND name=? ORDER BY started DESC LIMIT ?",
        )?;
        let rows = st.query_map(params![profile, name, limit], run_row)?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// `today`: counts since 00:00 UTC, test runs left out.
    ///
    /// # Errors
    /// SQLite.
    pub fn today(&self, profile: &str, name: &str) -> Result<Today, StoreError> {
        let start = clock::iso(clock::start_of_day(self.now()));
        Ok(self.c().query_row(
            "SELECT COUNT(*) AS runs, COALESCE(SUM(llm_calls), 0) AS llm, COALESCE(SUM(actions), 0) AS actions,\
             \x20COALESCE(SUM(status='failed'), 0) AS failed FROM wt_runs WHERE profile=? AND name=? AND started >= ?\
             \x20AND test=0",
            params![profile, name, start],
            |r| {
                Ok(Today {
                    runs: r.get(0)?,
                    llm: r.get(1)?,
                    actions: r.get(2)?,
                    failed: r.get(3)?,
                })
            },
        )?)
    }

    /// `failed_streak`: failed runs in a row since `since`; retries count only with `waiting`.
    ///
    /// # Errors
    /// SQLite.
    pub fn failed_streak(
        &self,
        profile: &str,
        name: &str,
        since: Option<&str>,
        waiting: bool,
    ) -> Result<i64, StoreError> {
        let conn = self.c();
        let mut st = conn.prepare(
            "SELECT status FROM wt_runs WHERE profile=? AND name=? AND test=0 AND status IN \
             ('ok', 'stopped', 'failed', ?) AND started >= ? ORDER BY started DESC, rowid DESC LIMIT 100",
        )?;
        let rows = st.query_map(
            params![
                profile,
                name,
                if waiting { "retrying" } else { "failed" },
                since.unwrap_or("")
            ],
            |r| r.get::<_, String>(0),
        )?;
        let mut n = 0;
        for status in rows {
            let status = status?;
            if status != "failed" && status != "retrying" {
                break;
            }
            n += 1;
        }
        Ok(n)
    }

    // --- parked runs -------------------------------------------------------------------------------------------

    /// `park`.
    ///
    /// # Errors
    /// SQLite or JSON.
    #[allow(clippy::too_many_arguments)] // the arguments of the Python method, one for one
    pub fn park(
        &self,
        run_id: &str,
        profile: &str,
        name: &str,
        step: i64,
        approval: i64,
        ctx: &Value,
        until: Timestamp,
    ) -> Result<(), StoreError> {
        let text = pyjson::dumps(ctx, &DumpOptions::no_ascii())?;
        let until = clock::iso(until);
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT OR REPLACE INTO wt_parked (run_id, profile, name, step, approval, ctx, until)\
                 \x20VALUES (?, ?, ?, ?, ?, ?, ?)",
                params![run_id, profile, name, step, approval, text, until],
            )?;
            Ok(())
        })
    }

    /// `parked`.
    ///
    /// # Errors
    /// SQLite or JSON.
    pub fn parked(&self) -> Result<Vec<Parked>, StoreError> {
        let rows: Vec<(String, String, String, i64, i64, String, String)> = {
            let conn = self.c();
            let mut st = conn.prepare("SELECT * FROM wt_parked")?;
            let it = st.query_map([], |r| {
                Ok((
                    r.get("run_id")?,
                    r.get("profile")?,
                    r.get("name")?,
                    r.get("step")?,
                    r.get("approval")?,
                    r.get("ctx")?,
                    r.get("until")?,
                ))
            })?;
            let mut v = Vec::new();
            for r in it {
                v.push(r?);
            }
            v
        };
        rows.into_iter()
            .map(|(run_id, profile, name, step, approval, ctx, until)| {
                Ok(Parked {
                    run_id,
                    profile,
                    name,
                    step,
                    approval,
                    ctx: pyjson::loads(&ctx)?,
                    until,
                })
            })
            .collect()
    }

    /// `unpark`.
    ///
    /// # Errors
    /// SQLite.
    pub fn unpark(&self, run_id: &str) -> Result<(), StoreError> {
        db::write(&mut self.c(), |tx| {
            tx.execute("DELETE FROM wt_parked WHERE run_id=?", params![run_id])?;
            Ok(())
        })
    }

    // --- builder sessions --------------------------------------------------------------------------------------

    /// `builder`.
    ///
    /// # Errors
    /// SQLite.
    pub fn builder(&self, profile: &str, name: &str) -> Result<Option<Builder>, StoreError> {
        Ok(self
            .c()
            .query_row(
                "SELECT * FROM wt_builders WHERE profile=? AND name=?",
                params![profile, name],
                |r| {
                    Ok(Builder {
                        profile: r.get("profile")?,
                        name: r.get("name")?,
                        session_id: r.get("session_id")?,
                        started: r.get("started")?,
                        request: r.get("request")?,
                        requester: r.get("requester")?,
                        conv: self
                            .codec
                            .conv_from_columns(r.get("chat_id")?, r.get("thread_id")?),
                        created: r.get("created")?,
                    })
                },
            )
            .optional()?)
    }

    /// `set_builder`: an existing builder only gets the new chat and thread.
    ///
    /// # Errors
    /// SQLite.
    pub fn set_builder(
        &self,
        profile: &str,
        name: &str,
        session_id: &str,
        request: &str,
        requester: &str,
        conv: &ConvKey,
    ) -> Result<(), StoreError> {
        let (chat, thread) = self.codec.conv_to_columns(conv);
        let created = clock::iso(self.now());
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "INSERT INTO wt_builders (profile, name, session_id, started, request, requester, chat_id, thread_id,\
                 \x20created) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?) ON CONFLICT(profile, name) DO UPDATE SET\
                 \x20chat_id=excluded.chat_id, thread_id=excluded.thread_id",
                params![profile, name, session_id, request, requester, chat, thread, created],
            )?;
            Ok(())
        })
    }

    /// `builder_started`.
    ///
    /// # Errors
    /// SQLite.
    pub fn builder_started(&self, profile: &str, name: &str) -> Result<(), StoreError> {
        db::write(&mut self.c(), |tx| {
            tx.execute(
                "UPDATE wt_builders SET started=1 WHERE profile=? AND name=?",
                params![profile, name],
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
