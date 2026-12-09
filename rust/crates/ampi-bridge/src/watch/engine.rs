//! The watcher engine of one profile: keeps the approved watchers in sync with ampi-tools' keeper, polls their
//! triggers, queues items, runs pipelines, parks runs that wait for the owner, writes run logs and status files,
//! and runs the builder (always on Opus). Port of `src/assistant_bridge/watch/engine.py` (`WatchEngine`); this file
//! has the core (the loops, the worker, a run and its end, parked runs, recovery); [`super::engine_ops`] has the
//! manual runs, tests, proposals, the builder and the status files, [`super::pipeline`] the steps.
//!
//! **Differences from Python** (docs/rust/stage2-bridge.md, section 24):
//! * A run is stopped through a [`CancelToken`] (a timeout, or the bridge stopping), never by dropping the future that
//!   runs a `claude` child (S2). `shutdown` cancels every run's token and awaits the workers.
//! * The workers, the resumed runs and the builds are awaited at shutdown (Python's `gather` of cancelled tasks).
//! * Time is wall-clock (civil) arithmetic, as `pydt.rs` and section 7.3 item 5.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError, Weak};
use std::time::{Duration, Instant};

use jiff::{SignedDuration, Timestamp};
use pyjson::{Dict, DumpOptions, Value};
use tokio::sync::{Notify, Semaphore};
use tokio::task::{AbortHandle, JoinHandle};
use watch_spec::Spec;
use watch_spec::py::{self, get, has, obj, set, str_of, truthy};

use super::failure::{
    FAILS_BEFORE_FAILING, PARKED_EVERY, RETRY_DELAYS, SOCIAL_FAILS, SYNC_EVERY,
    TRIGGER_FAILS_BEFORE_NOTICE, kept_error, should_retry,
};
use super::pipeline::{Resume, Stop};
use super::pydt::Dt;
use super::triggers;
use super::{Ask, AskTg, b64};
use super::{BoxFuture, Browse, PyError};
use crate::bot::Bot;
use crate::clock;
use crate::runner::CancelToken;
use crate::services::{self, ServiceError};
use crate::watchdb::{Item, ItemRow, RunUpdate, WatchDb};

pub(crate) const LOG: &str = "assistant_bridge.watch.engine";

/// The sandbox's request deadline is the script's `timeout` and this much more.
const SANDBOX_EXTRA: f64 = 30.0;
/// `browser_request`'s `BROWSE_TIMEOUT`.
const BROWSE_TIMEOUT: Duration = Duration::from_secs(75);

pub(crate) fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

// ------------------------------------------------------------------------------------------------- helpers

/// A `str` value.
pub(crate) fn sv(s: &str) -> Value {
    Value::str(s)
}

/// A dict from pairs, in order.
pub(crate) fn req(pairs: Vec<(&str, Value)>) -> Dict {
    let mut d = Dict::new();
    for (k, v) in pairs {
        d.insert(py::key(k), v);
    }
    d
}

/// `text[:n]` (characters).
pub(crate) fn chars_head(text: &str, n: usize) -> String {
    text.chars().take(n).collect()
}

/// `text[-n:]` (characters).
pub(crate) fn chars_tail(text: &str, n: usize) -> String {
    let count = text.chars().count();
    text.chars().skip(count.saturating_sub(n)).collect()
}

/// `str(uuid.uuid4())`.
pub(crate) fn new_uuid() -> Result<String, PyError> {
    clock::uuid4().map_err(|e| PyError::new("OSError", e.to_string()))
}

/// `now()` of `db.py`.
pub(crate) fn now() -> Timestamp {
    Timestamp::now()
}

/// `iso(now())`.
pub(crate) fn iso_now() -> String {
    clock::iso(now())
}

fn parse_ts(text: &str) -> Option<Timestamp> {
    text.parse::<Timestamp>().ok()
}

fn error_reply(text: &str, unavailable: bool) -> Dict {
    req(vec![
        ("ok", Value::Bool(false)),
        ("error", sv(text)),
        ("unavailable", Value::Bool(unavailable)),
    ])
}

/// An ordered map of paths to values, with Python dict semantics (an assignment to a key that is there keeps its place,
/// a removed key that comes back goes last).
#[derive(Debug, Clone, Default)]
pub struct OrdMap<V>(Vec<(String, V)>);

impl<V> OrdMap<V> {
    /// An empty map.
    #[must_use]
    pub fn new() -> Self {
        Self(Vec::new())
    }

    /// `d[k] = v`.
    pub fn insert(&mut self, k: &str, v: V) {
        match self.0.iter_mut().find(|(key, _)| key == k) {
            Some(slot) => slot.1 = v,
            None => self.0.push((k.to_owned(), v)),
        }
    }

    /// `d.pop(k, None)`.
    pub fn remove(&mut self, k: &str) -> Option<V> {
        let at = self.0.iter().position(|(key, _)| key == k)?;
        Some(self.0.remove(at).1)
    }

    /// `d.get(k)`.
    #[must_use]
    pub fn get(&self, k: &str) -> Option<&V> {
        self.0.iter().find(|(key, _)| key == k).map(|(_, v)| v)
    }

    /// The items in order.
    pub fn iter(&self) -> impl Iterator<Item = (&String, &V)> {
        self.0.iter().map(|(k, v)| (k, v))
    }

    /// `not d`.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// `d.clear()`.
    pub fn clear(&mut self) {
        self.0.clear();
    }
}

// ------------------------------------------------------------------------------------------------- types

/// `pipeline.Active`: an approved watcher as the engine runs it.
#[derive(Debug)]
pub struct Active {
    /// The profile.
    pub profile: String,
    /// The parsed snapshot.
    pub spec: Spec,
    /// `all` or `ask`.
    pub mode: String,
    /// `low`, `medium` or `high`.
    pub risk: String,
    /// `active`, `paused`, `failing` (or `draft` in a test); changes in place on a sync.
    pub status: Mutex<String>,
    /// The owner's original request.
    pub request: String,
}

impl Active {
    /// `Active.name`.
    #[must_use]
    pub fn name(&self) -> &str {
        &self.spec.name
    }

    /// `Active.origin`: `watcher:<profile>/<name>@<hash12>`.
    #[must_use]
    pub fn origin(&self) -> String {
        format!(
            "watcher:{}/{}@{}",
            self.profile,
            self.spec.name,
            chars_head(&self.spec.hash, 12)
        )
    }

    /// `Active.status`.
    #[must_use]
    pub fn status(&self) -> String {
        lock(&self.status).clone()
    }
}

/// `pipeline.RunState`.
#[derive(Debug)]
pub struct RunState {
    /// The run id.
    pub run_id: String,
    /// A test run.
    pub test: bool,
    /// `{"item", "steps", "run", "watcher", ...}` (a dict).
    pub ctx: Value,
    /// The watcher's saved data.
    pub space: OrdMap<Vec<u8>>,
    /// The step entries.
    pub log: Vec<Value>,
    /// AI calls so far.
    pub llm_calls: i64,
    /// Actions so far.
    pub actions: i64,
    /// What a test run would have sent or done.
    pub previews: Vec<String>,
    /// Changes of the saved data to push: path to bytes, or `None` for a deletion.
    pub space_dirty: OrdMap<Option<Vec<u8>>>,
}

impl RunState {
    fn ctx_dict(&mut self) -> &mut Dict {
        if !matches!(self.ctx, Value::Dict(_)) {
            self.ctx = Value::Dict(Dict::new());
        }
        match &mut self.ctx {
            Value::Dict(d) => d,
            _ => unreachable!("set just above"),
        }
    }

    /// `st.ctx[k] = v`.
    pub fn set_ctx(&mut self, k: &str, v: Value) {
        set(self.ctx_dict(), k, v);
    }

    /// `st.ctx["steps"]`.
    pub fn steps_mut(&mut self) -> &mut Dict {
        self.sub_dict("steps")
    }

    /// `st.ctx.setdefault("_pending", {})`.
    pub fn pending_mut(&mut self) -> &mut Dict {
        self.sub_dict("_pending")
    }

    fn sub_dict(&mut self, k: &str) -> &mut Dict {
        let d = self.ctx_dict();
        if !matches!(get(d, k), Value::Dict(_)) {
            set(d, k, Value::Dict(Dict::new()));
        }
        match d.get_mut(&py::key(k)) {
            Some(Value::Dict(inner)) => inner,
            _ => unreachable!("set just above"),
        }
    }
}

/// `WatcherTasks`.
#[derive(Debug, Default)]
pub struct WatcherTasks {
    /// The poll loops (aborted to stop them).
    pub polls: Mutex<Vec<AbortHandle>>,
    /// Wakes the worker (a new item).
    pub wake: Notify,
    /// Consecutive failed checks, by trigger identity.
    pub trigger_failures: Mutex<HashMap<String, u32>>,
    /// Daily-limit notices already sent (by day).
    pub told: Mutex<HashSet<String>>,
    /// The worker sleeps until then (a daily limit was reached).
    pub paused_until: Mutex<Option<Timestamp>>,
    /// The worker ends after its current run.
    pub stop: AtomicBool,
    /// The worker.
    pub worker: Mutex<Option<JoinHandle<()>>>,
}

/// The parts of the engine that change.
#[derive(Default)]
pub(crate) struct State {
    pub watchers: HashMap<String, Arc<Active>>,
    pub tasks: HashMap<String, Arc<WatcherTasks>>,
    /// `last_test`: name to (snapshot hash, report).
    pub last_test: HashMap<String, (String, String)>,
    pub builds: HashMap<String, JoinHandle<()>>,
    pub streak_since: HashMap<String, String>,
    pub home_timezone: Option<String>,
    /// `build_count = {today: n}`.
    pub build_count: (String, u32),
    /// `test_count = {today: n}`.
    pub test_count: (String, u32),
    pub resuming: HashSet<String>,
    pub synced: bool,
    pub status_dirty: bool,
    /// Workers of replaced versions that finish their run.
    pub draining: HashMap<String, JoinHandle<()>>,
    /// Resumed runs.
    pub background: Vec<JoinHandle<()>>,
}

/// The two slots of AI runs (`self.slots`): one structured and one agent step at a time.
pub struct Slots {
    /// Structured steps.
    pub structured: Semaphore,
    /// Agent steps.
    pub agent: Semaphore,
}

/// The engine of one profile.
pub struct Engine {
    me: Weak<Engine>,
    /// The profile's bot.
    pub bot: Arc<Bot>,
    /// The profile's name.
    pub profile: String,
    /// `profile.workspace`.
    pub workspace: PathBuf,
    /// `profile.timezone`.
    cfg_timezone: String,
    /// The watch database.
    pub db: Arc<WatchDb>,
    tools_socket: PathBuf,
    tg_socket: PathBuf,
    sandbox_socket: PathBuf,
    /// `data_dir / "watch-runs" / profile`.
    pub runs_dir: PathBuf,
    pub(crate) slots: Slots,
    pub(crate) st: Mutex<State>,
    sync_lock: tokio::sync::Mutex<()>,
    /// Held across `start_build`'s checks and its start.
    pub(crate) build_gate: Mutex<()>,
    /// Cancelled by `shutdown`: every run's token follows it.
    pub(crate) closing: CancelToken,
}

/// The askers `triggers::poll` takes: ampi-tools as the trusted bridge, tg-reader, the browser.
pub(crate) struct Askers(pub Arc<Engine>);

impl Ask for Askers {
    fn ask(&self, request: Value) -> BoxFuture<'_, Result<Value, PyError>> {
        Box::pin(async move {
            let payload = take_dict(request).unwrap_or_default();
            let resp = self.0.tools(payload, 300.0).await;
            if truthy(get(&resp, "unavailable")) {
                let e = get(&resp, "error");
                return Err(PyError::trigger(if truthy(e) {
                    str_of(e)
                } else {
                    "ampi-tools isn't reachable".to_owned()
                }));
            }
            Ok(Value::Dict(resp))
        })
    }
}

impl AskTg for Askers {
    fn ask_tg(&self, request: Value) -> BoxFuture<'_, Result<Value, PyError>> {
        Box::pin(async move {
            match services::ask(&self.0.tg_socket, &request, Duration::from_secs(120)).await {
                Ok(d) => Ok(Value::Dict(d)),
                Err(e) => Err(PyError::new(
                    if e.is_unavailable() {
                        "ServiceUnavailable"
                    } else {
                        "ServiceError"
                    },
                    e.message(),
                )),
            }
        })
    }
}

impl Browse for Askers {
    fn browse(&self, url: Value) -> BoxFuture<'_, Result<Value, PyError>> {
        Box::pin(async move { Ok(Value::Dict(self.0.browse_value(&url).await)) })
    }
}

impl Engine {
    /// `WatchEngine(bot, db, tools_socket=, tg_socket=, data_dir=)`.
    #[must_use]
    pub fn new(
        bot: Arc<Bot>,
        db: Arc<WatchDb>,
        tools_socket: PathBuf,
        tg_socket: PathBuf,
        data_dir: &Path,
    ) -> Arc<Self> {
        let profile = bot.profile().clone();
        Arc::new_cyclic(|me| Self {
            me: me.clone(),
            profile: profile.name.clone(),
            workspace: profile.workspace.clone(),
            cfg_timezone: profile.timezone.clone(),
            runs_dir: data_dir.join("watch-runs").join(&profile.name),
            bot,
            db,
            tools_socket,
            tg_socket,
            sandbox_socket: PathBuf::from(super::helpers::SANDBOX_SOCKET),
            slots: Slots {
                structured: Semaphore::new(1),
                agent: Semaphore::new(1),
            },
            st: Mutex::new(State {
                status_dirty: true,
                ..State::default()
            }),
            sync_lock: tokio::sync::Mutex::new(()),
            build_gate: Mutex::new(()),
            closing: CancelToken::new(),
        })
    }

    pub(crate) fn arc(&self) -> Arc<Engine> {
        self.me
            .upgrade()
            .unwrap_or_else(|| unreachable!("an engine lives in an Arc"))
    }

    /// `self.watchers.get(name)`.
    #[must_use]
    pub fn watcher(&self, name: &str) -> Option<Arc<Active>> {
        lock(&self.st).watchers.get(name).cloned()
    }

    /// Whether a sync has reached the keeper once (`_synced`).
    #[must_use]
    pub fn is_synced(&self) -> bool {
        lock(&self.st).synced
    }

    /// The names and versions of the approved watchers (for the protect list).
    #[must_use]
    pub fn watchers(&self) -> Vec<Arc<Active>> {
        lock(&self.st).watchers.values().cloned().collect()
    }

    // --- service calls ---------------------------------------------------------------------------

    /// `tools(payload, timeout)`: an ampi-tools request as the trusted bridge. A failure is
    /// `{"ok": false, "error": ..., "unavailable": bool}`.
    pub async fn tools(&self, mut payload: Dict, timeout: f64) -> Dict {
        if str_of(get(&payload, "cmd")).starts_with("watch.") && !has(&payload, "profile") {
            set(&mut payload, "profile", sv(&self.profile));
        }
        let d = Duration::try_from_secs_f64(timeout).unwrap_or(Duration::from_secs(300));
        match services::ask(&self.tools_socket, &Value::Dict(payload), d).await {
            Ok(d) => d,
            Err(e @ (ServiceError::Failed(_) | ServiceError::Unavailable(_))) => {
                error_reply(e.message(), e.is_unavailable())
            }
        }
    }

    /// `_sandbox(req)`.
    pub(crate) async fn sandbox(&self, request: &Value, timeout: f64) -> Dict {
        let d =
            Duration::try_from_secs_f64(timeout + SANDBOX_EXTRA).unwrap_or(Duration::from_secs(90));
        match services::ask(&self.sandbox_socket, request, d).await {
            Ok(r) => r,
            Err(e) => req(vec![
                ("ok", Value::Bool(false)),
                (
                    "error",
                    sv(&format!(
                        "the script sandbox isn't reachable ({})",
                        e.message()
                    )),
                ),
            ]),
        }
    }

    /// `_browse(url)`.
    pub(crate) async fn browse(&self, url: &str) -> Dict {
        self.browse_value(&sv(url)).await
    }

    async fn browse_value(&self, url: &Value) -> Dict {
        let payload = obj(vec![
            ("op", sv("read")),
            ("url", url.clone()),
            ("text", Value::Bool(true)),
            ("origin", Value::Null),
        ]);
        browser_request(&payload).await.unwrap_or_else(|| {
            req(vec![
                ("ok", Value::Bool(false)),
                ("error", sv("the browser is busy")),
            ])
        })
    }

    /// `_social(name)`.
    pub(crate) fn social(&self, name: Option<&str>) -> bool {
        name.and_then(|n| self.watcher(n))
            .is_some_and(|w| w.spec.social())
    }

    /// `_notify_text(text, fmt, name, social)`: a message from a watcher to the owner. The error is what the pipeline
    /// turns into a `StepError`.
    pub(crate) async fn notify_text(
        &self,
        text: &str,
        fmt: &str,
        name: Option<&str>,
        social: bool,
    ) -> Result<(), String> {
        // the running version's flag (the watcher may be replaced meanwhile)
        let social = social || self.social(name);
        // rich (the default): formatted, but [text](url) stays as written; markdown: links too (the pipeline has
        // defanged outside text); plain: exactly as written.
        let styled = fmt == "rich" || fmt == "markdown";
        let header = match name {
            Some(n) if !n.is_empty() => {
                if styled {
                    format!("\u{1F514} **{n}**\n\n")
                } else {
                    format!("\u{1F514} {n}\n\n")
                }
            }
            _ => String::new(),
        };
        let mut thread: i64 = 0;
        if let Some(n) = name.filter(|n| !n.is_empty()) {
            let got = self
                .tools(
                    req(vec![("cmd", sv("watch.settings")), ("name", sv(n))]),
                    5.0,
                )
                .await;
            if truthy(get(&got, "ok")) {
                thread = match get(&got, "thread") {
                    Value::Int(i) => i.to_i64().unwrap_or(0),
                    Value::Bool(b) => i64::from(*b),
                    _ => 0,
                };
            }
        }
        let body = format!("{header}{text}");
        let links = fmt == "markdown";
        let owner = self.bot.owner_chat_id();
        let send = |thread: i64| {
            let body = body.clone();
            async move {
                let key = channel::ConvKey::from_native(owner, thread);
                self.bot
                    .send_watch_text(&key, &body, styled, links, social)
                    .await
            }
        };
        let mut result = send(thread).await;
        if let Err(e) = &result
            && thread != 0
            && e.error.kind == channel::ErrorKind::Refused
        {
            result = send(0).await;
        }
        match result {
            Ok(()) => Ok(()),
            Err(e) => {
                if social {
                    log::warn!(
                        target: LOG,
                        "[{}] watcher message failed: {}",
                        self.profile,
                        "ChannelError"
                    );
                    let later = e.error.kind == channel::ErrorKind::Transient;
                    return Err(format!(
                        "couldn't send the message ({})",
                        if later {
                            "temporary problem"
                        } else {
                            "refused"
                        }
                    ));
                }
                log::warn!(target: LOG, "[{}] watcher message failed: {e}", self.profile);
                Err(format!("couldn't send the message: {e}"))
            }
        }
    }

    /// `notify(text)`: a short plain message to the owner's private chat.
    pub async fn notify(&self, text: &str) {
        self.bot.notify_owner(text).await;
    }

    // --- main loop ----------------------------------------------------------------------------------

    /// `run_forever`: starts 3 s after the bridge, recovers, then loops every 5 s (a sync every 60 s, a look at the
    /// parked runs every 20 s once synced, the status files when they changed).
    pub async fn run_forever(self: Arc<Self>) {
        tokio::time::sleep(Duration::from_secs(3)).await;
        if let Err(e) = self.recover().await {
            log::error!(target: LOG, "[{}] recovering watcher runs failed\n{e}", self.profile);
        }
        let mut last_sync: Option<Instant> = None;
        let mut last_parked: Option<Instant> = None;
        loop {
            if last_sync.is_none_or(|t| t.elapsed() >= Duration::from_secs(u64::from(SYNC_EVERY))) {
                last_sync = Some(Instant::now());
                self.sync().await;
            }
            // Parked runs resume only once the approved watchers are known (else they'd look deleted).
            let synced = lock(&self.st).synced;
            if synced
                && last_parked
                    .is_none_or(|t| t.elapsed() >= Duration::from_secs(u64::from(PARKED_EVERY)))
            {
                last_parked = Some(Instant::now());
                if let Err(e) = self.check_parked().await {
                    log::error!(target: LOG, "[{}] watcher engine loop failed; continuing\n{e}", self.profile);
                }
            }
            let dirty = std::mem::take(&mut lock(&self.st).status_dirty);
            if dirty {
                self.write_status().await;
            }
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    }

    /// `timezone`: the owner's timezone: personal info if set there, else the profile's config.
    #[must_use]
    pub fn timezone(&self) -> String {
        lock(&self.st)
            .home_timezone
            .clone()
            .unwrap_or_else(|| self.cfg_timezone.clone())
    }

    async fn refresh_timezone(&self) {
        let resp = self
            .tools(req(vec![("cmd", sv("home.timezone"))]), 300.0)
            .await;
        if !truthy(get(&resp, "ok")) {
            return;
        }
        let tz = get(&resp, "timezone");
        let current = lock(&self.st).home_timezone.clone();
        if matches!(tz, Value::Null) && current.is_some() {
            log::info!(target: LOG, "[{}] timezone removed from personal info; using the config's", self.profile);
            lock(&self.st).home_timezone = None;
            return;
        }
        if let Value::Str(p) = tz {
            let name = p.to_string_lossy().into_owned();
            if current.as_deref() != Some(name.as_str()) {
                if crate::zone::zone(&name).is_err() {
                    log::warn!(target: LOG, "[{}] ignoring unknown timezone {} from personal info", self.profile, py::repr(&name));
                    return;
                }
                log::info!(target: LOG, "[{}] timezone from personal info: {name}", self.profile);
                lock(&self.st).home_timezone = Some(name);
            }
        }
    }

    /// `sync_soon`: a sync that waits for one that is running (`sync` itself is serialized).
    pub async fn sync_soon(&self) {
        self.sync().await;
    }

    /// `sync`: the approved watchers from the keeper; new versions are parsed and started, removed ones stopped.
    /// Serialized (Python's callers could overlap two of them at an await and start a task set twice).
    pub async fn sync(&self) {
        let _guard = self.sync_lock.lock().await;
        self.sync_locked().await;
    }

    async fn sync_locked(&self) {
        let resp = self
            .tools(req(vec![("cmd", sv("watch.list"))]), 300.0)
            .await;
        if !truthy(get(&resp, "ok")) {
            if !truthy(get(&resp, "unavailable")) {
                log::warn!(target: LOG, "[{}] watch.list: {}", self.profile, str_of(get(&resp, "error")));
            }
            return;
        }
        lock(&self.st).synced = true;
        self.refresh_timezone().await;
        let mut seen: HashSet<String> = HashSet::new();
        let infos = match get(&resp, "watchers") {
            Value::List(l) => l.clone(),
            _ => Vec::new(),
        };
        for info in &infos {
            let Value::Dict(info) = info else { continue };
            let (Value::Str(name), Value::Str(status)) = (get(info, "name"), get(info, "status"))
            else {
                continue;
            };
            let (name, status) = (
                name.to_string_lossy().into_owned(),
                status.to_string_lossy().into_owned(),
            );
            if !["active", "paused", "failing"].contains(&status.as_str()) {
                continue;
            }
            seen.insert(name.clone());
            let mut current = self.watcher(&name);
            let hash = get(info, "hash");
            let differs = current.as_ref().is_none_or(
                |c| !matches!(hash, Value::Str(h) if h.as_str() == Some(c.spec.hash.as_str())),
            );
            if differs {
                let got = self
                    .tools(
                        req(vec![("cmd", sv("watch.get")), ("name", sv(&name))]),
                        300.0,
                    )
                    .await;
                if !truthy(get(&got, "ok")) {
                    continue;
                }
                let spec = match self.parse_snapshot(&name, &got) {
                    Ok(s) => s,
                    Err(e) => {
                        log::error!(target: LOG, "[{}] watcher {name}: approved snapshot doesn't parse: {e}", self.profile);
                        continue;
                    }
                };
                if !matches!(get(&got, "hash"), Value::Str(h) if h.as_str() == Some(spec.hash.as_str()))
                {
                    log::error!(target: LOG, "[{}] watcher {name}: snapshot hash mismatch; not running it", self.profile);
                    continue;
                }
                self.stop_tasks(&name);
                let text = |k: &str, default: &str| {
                    if has(&got, k) {
                        str_of(get(&got, k))
                    } else {
                        default.to_owned()
                    }
                };
                let made = Arc::new(Active {
                    profile: self.profile.clone(),
                    spec,
                    mode: text("mode", "ask"),
                    risk: text("risk", "high"),
                    status: Mutex::new(text("status", &status)),
                    request: text("request", ""),
                });
                let mut st = lock(&self.st);
                st.watchers.insert(name.clone(), Arc::clone(&made));
                // a new version starts with a clean failure count
                st.streak_since.insert(name.clone(), iso_now());
                st.status_dirty = true;
                drop(st);
                current = Some(made);
            }
            let Some(current) = current else { continue };
            if current.status() != status {
                let mut st = lock(&self.st);
                if status == "active" {
                    // resumed: count failures from here
                    st.streak_since.insert(name.clone(), iso_now());
                }
                *lock(&current.status) = status.clone();
                st.status_dirty = true;
            }
            let running = lock(&self.st).tasks.contains_key(&name);
            if status == "active" && !running {
                self.start_tasks(&current);
            } else if status != "active" && running {
                self.stop_tasks(&name);
            }
        }
        let gone: Vec<String> = lock(&self.st)
            .watchers
            .keys()
            .filter(|n| !seen.contains(*n))
            .cloned()
            .collect();
        for name in gone {
            self.stop_tasks(&name);
            let mut st = lock(&self.st);
            st.watchers.remove(&name);
            st.status_dirty = true;
        }
    }

    /// `{p: base64.b64decode(d) for p, d in got["files"].items()}` and `ws.parse(files, expected_name=name)`.
    fn parse_snapshot(&self, name: &str, got: &Dict) -> Result<Spec, String> {
        let Value::Dict(files) = get(got, "files") else {
            return Err("KeyError: 'files'".to_owned());
        };
        let mut map = watch_spec::Files::new();
        for (p, d) in files {
            let Value::Str(d) = d else {
                return Err(
                    "TypeError: argument should be a bytes-like object or ASCII string".to_owned(),
                );
            };
            let raw = b64::decode(&d.to_string_lossy())
                .map_err(|e| format!("{}: {}", e.class, e.text))?;
            map.insert(p.to_string_lossy().into_owned(), raw);
        }
        watch_spec::parse(&map, Some(name)).map_err(|e| match e {
            watch_spec::Error::Spec(m) => m,
            watch_spec::Error::Crash { message, .. } => message,
        })
    }

    pub(crate) fn start_tasks(&self, w: &Arc<Active>) {
        // A second guard behind `sync`'s lock: a set that is still there is stopped, never orphaned.
        self.stop_tasks(w.name());
        let wt = Arc::new(WatcherTasks::default());
        let me = self.arc();
        {
            let mut polls = lock(&wt.polls);
            for t in &w.spec.triggers {
                if str_of(get_value(t, "type")) != "manual" {
                    let (me, w, t, wt2) =
                        (Arc::clone(&me), Arc::clone(w), t.clone(), Arc::clone(&wt));
                    polls.push(
                        tokio::spawn(async move { me.poll_loop(w, t, wt2).await }).abort_handle(),
                    );
                }
            }
        }
        // the old version's worker finishing its current run
        let previous = {
            let mut st = lock(&self.st);
            st.tasks.insert(w.name().to_owned(), Arc::clone(&wt));
            st.draining.remove(w.name())
        };
        let (w2, wt2) = (Arc::clone(w), Arc::clone(&wt));
        let handle = tokio::spawn(async move { me.worker(w2, wt2, previous).await });
        *lock(&wt.worker) = Some(handle);
    }

    /// `_stop_tasks`: stops checking at once; a run in progress finishes first (pausing must not cut a run in half).
    pub(crate) fn stop_tasks(&self, name: &str) {
        let mut st = lock(&self.st);
        let Some(wt) = st.tasks.remove(name) else {
            return;
        };
        for a in lock(&wt.polls).drain(..) {
            a.abort();
        }
        wt.stop.store(true, Ordering::SeqCst);
        wt.wake.notify_one();
        if let Some(h) = lock(&wt.worker).take()
            && !h.is_finished()
        {
            st.draining.insert(name.to_owned(), h);
        }
    }

    /// `shutdown`: cancels the runs, stops the loops and awaits the workers, the resumed runs and the builds.
    pub async fn shutdown(&self) {
        self.closing.cancel();
        let (mut handles, tasks): (Vec<JoinHandle<()>>, Vec<String>) = {
            let mut st = lock(&self.st);
            let mut hs: Vec<JoinHandle<()>> = Vec::new();
            for (_, h) in st.draining.drain() {
                hs.push(h);
            }
            hs.append(&mut st.background);
            for (_, h) in st.builds.drain() {
                hs.push(h);
            }
            (hs, st.tasks.keys().cloned().collect())
        };
        for name in tasks {
            let worker = lock(&self.st)
                .tasks
                .get(&name)
                .and_then(|wt| lock(&wt.worker).take());
            if let Some(w) = worker {
                handles.push(w);
            }
            self.stop_tasks(&name);
            if let Some(h) = lock(&self.st).draining.remove(&name) {
                handles.push(h);
            }
        }
        for h in handles {
            let _ = h.await;
        }
    }

    // --- triggers -------------------------------------------------------------------------------------

    async fn poll_loop(self: Arc<Self>, w: Arc<Active>, t: Value, wt: Arc<WatcherTasks>) {
        let ident = match watch_spec::trigger_identity(&t) {
            Ok(i) => i,
            Err(e) => {
                log::error!(target: LOG, "[{}] watcher {} trigger: {e:?}", self.profile, w.name());
                return;
            }
        };
        let kind = str_of(get_value(&t, "type"));
        let interval = if kind == "time.every" || kind == "time.at" {
            30.0
        } else {
            number(get_value(&t, "every_minutes")) * 60.0
        };
        tokio::time::sleep(Duration::from_secs(2)).await;
        let askers = Askers(Arc::clone(&self));
        loop {
            let outcome = self.poll_once(&w, &t, &ident, &wt, &askers).await;
            match outcome {
                Ok(()) => {}
                Err(e) => {
                    let n = {
                        let mut f = lock(&wt.trigger_failures);
                        let n = f.get(&ident).copied().unwrap_or(0) + 1;
                        f.insert(ident.clone(), n);
                        n
                    };
                    log::warn!(target: LOG, "[{}] watcher {} trigger {kind}: {e}", self.profile, w.name());
                    if n == TRIGGER_FAILS_BEFORE_NOTICE && !e.contains("isn't set up yet") {
                        let when = watch_spec::trigger_text(&t).unwrap_or_default();
                        self.notify(&format!(
                            "\u{26A0}\u{FE0F} Watcher {} can't check {when}: {}",
                            w.name(),
                            chars_head(&e, 300)
                        ))
                        .await;
                    }
                }
            }
            tokio::time::sleep(Duration::from_secs_f64(interval.max(0.0))).await;
        }
    }

    async fn poll_once(
        &self,
        w: &Active,
        t: &Value,
        ident: &str,
        wt: &WatcherTasks,
        askers: &Askers,
    ) -> Result<(), String> {
        let state = self
            .db
            .trigger_state(&self.profile, w.name(), ident)
            .map_err(|e| e.to_string())?;
        let now = Dt::utc(now()).map_err(|e| e.to_string())?;
        let tz = self.timezone();
        let (items, new_state) =
            triggers::poll(t, state.as_ref(), askers, askers, askers, &tz, &now)
                .await
                .map_err(|e| e.message)?;
        if !items.is_empty() {
            self.db
                .enqueue(
                    &self.profile,
                    w.name(),
                    ident,
                    &str_of(get_value(t, "type")),
                    &items,
                    number(get_value(t, "ttl_minutes")),
                    truthy(get_value(t, "latest_only")),
                )
                .map_err(|e| e.to_string())?;
            wt.wake.notify_one();
        }
        self.db
            .set_trigger_state(&self.profile, w.name(), ident, &new_state)
            .map_err(|e| e.to_string())?;
        let failed = lock(&wt.trigger_failures).get(ident).copied().unwrap_or(0);
        if failed >= TRIGGER_FAILS_BEFORE_NOTICE {
            let when = watch_spec::trigger_text(t).map_err(|e| format!("{e:?}"))?;
            self.notify(&format!(
                "\u{2705} Watcher {}: checking {when} works again.",
                w.name()
            ))
            .await;
        }
        lock(&wt.trigger_failures).insert(ident.to_owned(), 0);
        Ok(())
    }

    // --- the worker -----------------------------------------------------------------------------------

    async fn worker(
        self: Arc<Self>,
        w: Arc<Active>,
        wt: Arc<WatcherTasks>,
        previous: Option<JoinHandle<()>>,
    ) {
        if let Some(p) = previous {
            let _ = p.await;
        }
        while !wt.stop.load(Ordering::SeqCst) && !self.closing.is_cancelled() {
            let paused = *lock(&wt.paused_until);
            if let Some(until) = paused
                && now() < until
            {
                tokio::select! {
                    () = tokio::time::sleep(Duration::from_secs(60)) => {}
                    () = self.closing.cancelled() => {}
                }
                continue;
            }
            *lock(&wt.paused_until) = None;
            let row = match self.db.next_item(&self.profile, w.name()) {
                Ok(r) => r,
                Err(e) => {
                    log::error!(target: LOG, "[{}] watcher {}: next item: {e}", self.profile, w.name());
                    tokio::time::sleep(Duration::from_secs(5)).await;
                    continue;
                }
            };
            let Some(row) = row else {
                tokio::select! {
                    () = wt.wake.notified() => {}
                    () = tokio::time::sleep(Duration::from_secs(30)) => {}
                    () = self.closing.cancelled() => {}
                }
                continue;
            };
            match self.run_item(&w, &row, Some(&wt)).await {
                Ok(_) => {}
                Err(Stop::Cancelled) => return,
                Err(Stop::Crash(e)) => {
                    if w.spec.social() {
                        // the exception's text could quote a message
                        log::error!(target: LOG, "[{}] watcher {}: run crashed", self.profile, w.name());
                    } else {
                        log::error!(target: LOG, "[{}] watcher {}: run crashed\n{e}", self.profile, w.name());
                    }
                    let _ = self.db.set_item(row.id, "failed", None);
                }
            }
        }
    }

    fn cap_reached(&self, w: &Active) -> Result<Option<String>, PyError> {
        let today = self
            .db
            .today(&self.profile, w.name())
            .map_err(|e| PyError::new("StoreError", e.to_string()))?;
        let lim = w.spec.limits;
        if today.runs >= lim.runs_per_day {
            return Ok(Some(format!("{} runs", lim.runs_per_day)));
        }
        let steps = &w.spec.steps;
        if today.llm >= lim.llm_calls_per_day
            && steps.iter().any(|s| str_of(get_value(s, "type")) == "llm")
        {
            return Ok(Some(format!("{} AI calls", lim.llm_calls_per_day)));
        }
        if today.actions >= lim.actions_per_day && lim.actions_per_day > 0 {
            let entries = watch_spec::manifest(&w.spec)?;
            if entries
                .iter()
                .any(|e| str_of(get_value(e, "kind")) == "action" && truthy(get_value(e, "write")))
            {
                return Ok(Some(format!("{} actions", lim.actions_per_day)));
            }
        }
        Ok(None)
    }

    /// `run_item`: one queued item through its watcher; returns the final status (or `capped`).
    ///
    /// # Errors
    /// [`Stop::Cancelled`] when the bridge is stopping (the run is requeued or marked first); [`Stop::Crash`] for
    /// anything Python lets propagate.
    pub async fn run_item(
        &self,
        w: &Arc<Active>,
        row: &Item,
        wt: Option<&WatcherTasks>,
    ) -> Result<String, Stop> {
        if let Some(cap) = self.cap_reached(w)? {
            let tomorrow = clock::start_of_day(
                now()
                    .checked_add(SignedDuration::from_hours(24))
                    .unwrap_or_else(|_| now()),
            );
            if let Some(wt) = wt {
                *lock(&wt.paused_until) = Some(tomorrow);
            }
            let day = &iso_now()[..10];
            let key = format!("cap-{day}");
            let first = wt.is_none_or(|wt| lock(&wt.told).insert(key));
            if first {
                self.notify(&format!(
                    "\u{23F8} Watcher {} reached its daily limit ({cap}); it continues tomorrow. New items wait in its queue.",
                    w.name()
                ))
                .await;
            }
            return Ok("capped".to_owned());
        }
        let run_id = self
            .db
            .start_run(
                &self.profile,
                w.name(),
                &w.spec.hash,
                Some(row.id),
                &row.trigger,
                false,
            )
            .map_err(store_crash)?;
        self.db
            .set_item(row.id, "running", Some(&run_id))
            .map_err(store_crash)?;
        let mut st = self
            .new_state(w, &run_id, row.item.clone(), &row.trigger, false, None)
            .await?;
        match self.execute(w, &mut st, 0, None).await {
            Ok(status) => self.finish(w, &mut st, status, Some(row), wt).await,
            Err(Stop::Cancelled) => {
                self.cancelled(&st, Some(row.id));
                Err(Stop::Cancelled)
            }
            Err(e) => Err(e),
        }
    }

    /// `_cancelled`: the bridge is stopping in the middle of a run: requeue it if nothing was done yet, else mark it.
    pub(crate) fn cancelled(&self, st: &RunState, row: Option<i64>) {
        if st.actions != 0 {
            self.logged(self.db.update_run(
                &st.run_id,
                &RunUpdate {
                    status: Some("maybe".to_owned()),
                    actions: Some(st.actions),
                    error: Some(Some(
                        "stopped during the run; an action may have happened".to_owned(),
                    )),
                    ..RunUpdate::default()
                },
            ));
            if let Some(id) = row {
                self.logged(self.db.set_item(id, "failed", None));
            }
        } else {
            self.logged(self.db.update_run(
                &st.run_id,
                &RunUpdate {
                    status: Some("cancelled".to_owned()),
                    error: Some(Some("stopped before any action".to_owned())),
                    ..RunUpdate::default()
                },
            ));
            if let Some(id) = row {
                self.logged(self.db.requeue(id));
            }
        }
    }

    /// Python raises a store error out of `_cancelled`; the bridge is stopping then, so Rust logs it instead.
    fn logged(&self, r: Result<(), crate::error::StoreError>) {
        if let Err(e) = r {
            log::error!(target: LOG, "[{}] stopping a run: the store failed: {e}", self.profile);
        }
    }

    /// `_mark_acting`: called before anything that may act, so a crash right after it is never retried blindly.
    /// A store error is raised like Python's (the step crashes before anything is sent).
    pub(crate) fn mark_acting(&self, run_id: &str, actions: i64) -> Result<(), Stop> {
        mark_acting_on(&self.db, run_id, actions)
    }

    /// `_new_state`.
    pub(crate) async fn new_state(
        &self,
        w: &Active,
        run_id: &str,
        item: Value,
        trigger: &str,
        test: bool,
        space: Option<OrdMap<Vec<u8>>>,
    ) -> Result<RunState, Stop> {
        let space = match space {
            Some(s) => s,
            None => {
                let got = self
                    .tools(
                        req(vec![("cmd", sv("watch.space_get")), ("name", sv(w.name()))]),
                        300.0,
                    )
                    .await;
                let mut map = OrdMap::new();
                if truthy(get(&got, "ok"))
                    && let Value::Dict(files) = get(&got, "files")
                {
                    for (p, d) in files {
                        let raw = b64::decode_value(d)?;
                        map.insert(&p.to_string_lossy(), raw);
                    }
                }
                map
            }
        };
        let date = {
            let z = now().to_zoned(crate::zone::local());
            format!("{:04}-{:02}-{:02}", z.year(), z.month(), z.day())
        };
        let ctx = obj(vec![
            ("item", item),
            ("steps", Value::Dict(Dict::new())),
            (
                "run",
                obj(vec![
                    ("id", sv(run_id)),
                    ("time", sv(&iso_now())),
                    ("trigger", sv(trigger)),
                    ("test", Value::Bool(test)),
                    ("date", sv(&date)),
                ]),
            ),
            ("watcher", obj(vec![("name", sv(w.name()))])),
        ]);
        Ok(RunState {
            run_id: run_id.to_owned(),
            test,
            ctx,
            space,
            log: Vec::new(),
            llm_calls: 0,
            actions: 0,
            previews: Vec::new(),
            space_dirty: OrdMap::new(),
        })
    }

    /// `_execute`: the pipeline with the run's time limit.
    pub(crate) async fn execute(
        &self,
        w: &Arc<Active>,
        st: &mut RunState,
        start: usize,
        resume: Option<Resume>,
    ) -> Result<String, Stop> {
        let step_max = w
            .spec
            .steps
            .iter()
            .map(|s| match get_value(s, "timeout") {
                Value::Int(n) => n.to_i64().unwrap_or(60),
                Value::Float(f) => *f as i64,
                Value::Bool(b) => i64::from(*b),
                _ => 60,
            })
            .max()
            .unwrap_or(60);
        let timeout = w.spec.limits.run_timeout.max(step_max + 60);
        let token = CancelToken::new();
        let mut timed_out = false;
        let mut stopping = false;
        let sleep = tokio::time::sleep(Duration::from_secs(u64::try_from(timeout).unwrap_or(0)));
        tokio::pin!(sleep);
        let result = {
            let fut = self.pipeline_run(w, st, start, resume, &token);
            tokio::pin!(fut);
            loop {
                tokio::select! {
                    r = &mut fut => break r,
                    () = &mut sleep, if !timed_out && !stopping => {
                        timed_out = true;
                        token.cancel();
                    }
                    () = self.closing.cancelled(), if !timed_out && !stopping => {
                        stopping = true;
                        token.cancel();
                    }
                }
            }
        };
        if timed_out && matches!(result, Err(Stop::Cancelled)) {
            st.set_ctx(
                "error",
                sv(&format!("the run took longer than {timeout} s")),
            );
            return Ok("failed".to_owned());
        }
        result
    }

    async fn push_space(&self, w: &Active, st: &mut RunState) -> bool {
        if st.test || st.space_dirty.is_empty() {
            return true;
        }
        let mut changes = Dict::new();
        for (p, d) in st.space_dirty.iter() {
            changes.insert(
                py::key(p),
                d.as_ref().map_or(Value::Null, |d| sv(&b64::encode(d))),
            );
        }
        let resp = self
            .tools(
                req(vec![
                    ("cmd", sv("watch.space_put")),
                    ("name", sv(w.name())),
                    ("hash", sv(&w.spec.hash)),
                    ("run", sv(&st.run_id)),
                    ("changes", Value::Dict(changes)),
                ]),
                300.0,
            )
            .await;
        st.space_dirty.clear();
        if !truthy(get(&resp, "ok")) {
            let e = chars_head(&str_of(get(&resp, "error")), 500);
            st.log.push(obj(vec![
                ("id", sv("(space)")),
                ("status", sv("error")),
                ("error", sv(&e)),
            ]));
            log::warn!(target: LOG, "[{}] watcher {}: saving space failed: {}", self.profile, w.name(), str_of(get(&resp, "error")));
            return false;
        }
        true
    }

    /// `_finish`: what a run's end does: its data, parking, retries, the run record and file, notices.
    pub(crate) async fn finish(
        &self,
        w: &Arc<Active>,
        st: &mut RunState,
        mut status: String,
        row: Option<&Item>,
        wt: Option<&WatcherTasks>,
    ) -> Result<String, Stop> {
        let _ = wt;
        let social = w.spec.social();
        if status == "failed" && social {
            // Which step failed and whether it could pass (never its text): the watcher's script counts only failures
            // that are about the messages themselves.
            let e = ctx_get(&st.ctx, "error");
            let f = super::failure::failure(&if truthy(&e) { e } else { sv("") })?;
            let text = pyjson::dumps(
                &obj(vec![
                    ("step", sv(&f.step)),
                    ("transient", Value::Bool(f.transient)),
                ]),
                &DumpOptions::default(),
            )
            .map_err(|e| PyError::from(watch_spec::Error::from_dump(&e)))?;
            st.space_dirty
                .insert("failure.json", Some(text.into_bytes()));
        }
        if !self.push_space(w, st).await && !status.starts_with("parked:") {
            // Its saved data (seen lists, last values) didn't stick: the next run would misbehave silently.
            status = "failed".to_owned();
            if !has_ctx(&st.ctx, "error") {
                st.set_ctx("error", sv("saving the watcher's data failed"));
            }
        }
        let mut error = ctx_get(&st.ctx, "error");
        if status.starts_with("parked:") && social {
            status = "failed".to_owned();
            let e = "a watcher that reads Instagram/Threads can't wait for an approval";
            error = sv(e);
            st.set_ctx("error", error.clone());
        }
        if let Some(rest) = status.strip_prefix("parked:") {
            let approval: i64 = rest.parse().unwrap_or(0);
            let last = st
                .log
                .last()
                .map(|e| str_of(get_value(e, "id")))
                .unwrap_or_default();
            let step_index = w
                .spec
                .steps
                .iter()
                .position(|s| str_of(get_value(s, "id")) == last)
                .ok_or_else(|| Stop::Crash("StopIteration".to_owned()))?;
            let saved = obj(vec![
                ("ctx", st.ctx.clone()),
                ("log", Value::List(st.log.clone())),
                ("llm", Value::int(st.llm_calls)),
                ("actions", Value::int(st.actions)),
                ("hash", sv(&w.spec.hash)),
                ("item_id", row.map_or(Value::Null, |r| Value::int(r.id))),
            ]);
            self.db
                .park(
                    &st.run_id,
                    &self.profile,
                    w.name(),
                    i64::try_from(step_index).unwrap_or(0),
                    approval,
                    &saved,
                    super::helpers::approval_until(now()),
                )
                .map_err(store_crash)?;
            self.db
                .update_run(
                    &st.run_id,
                    &RunUpdate {
                        status: Some("parked".to_owned()),
                        steps_done: Some(i64::try_from(st.log.len()).unwrap_or(0)),
                        llm_calls: Some(st.llm_calls),
                        actions: Some(st.actions),
                        ..RunUpdate::default()
                    },
                )
                .map_err(store_crash)?;
            if let Some(r) = row {
                self.db
                    .set_item(r.id, "parked", None)
                    .map_err(store_crash)?;
            }
            self.write_run_file(w, st, "parked");
            return Ok(status);
        }
        let fin = status.clone();
        let mut retry = false;
        if fin == "failed"
            && let Some(r) = row
            && should_retry(st.actions, &error)?
        {
            let attempts = usize::try_from(r.attempts).unwrap_or(0);
            // A newer check replaces the one waiting for its retry, so its attempts never run out: count runs as well.
            if attempts < RETRY_DELAYS.len() && !(social && self.waiting_too_long(w)) {
                retry = true;
                let at = now()
                    .checked_add(SignedDuration::from_secs(i64::from(RETRY_DELAYS[attempts])))
                    .unwrap_or_else(|_| now());
                self.db.retry_item(r.id, at).map_err(store_crash)?;
            }
        }
        let error = kept_error(social, &error)?;
        let summary = summary_of(st);
        let error_text = match &error {
            Value::Null => String::new(),
            other if !truthy(other) => String::new(),
            other => chars_head(&str_of(other), 1000),
        };
        self.db
            .update_run(
                &st.run_id,
                &RunUpdate {
                    status: Some(if retry {
                        "retrying".to_owned()
                    } else {
                        fin.clone()
                    }),
                    steps_done: Some(i64::try_from(st.log.len()).unwrap_or(0)),
                    llm_calls: Some(st.llm_calls),
                    actions: Some(st.actions),
                    error: Some(if error_text.is_empty() {
                        None
                    } else {
                        Some(error_text)
                    }),
                    summary: Some(Some(chars_head(&summary, 500))),
                    ..RunUpdate::default()
                },
            )
            .map_err(store_crash)?;
        if let Some(r) = row
            && !retry
        {
            self.db
                .set_item(
                    r.id,
                    if fin == "ok" || fin == "stopped" {
                        "done"
                    } else {
                        "failed"
                    },
                    None,
                )
                .map_err(store_crash)?;
        }
        self.write_run_file(w, st, &fin);
        let mut told = false; // ampi-tools reports it, with what was done
        if !st.test && w.risk == "high" && st.actions != 0 {
            let got = self
                .tools(
                    req(vec![("cmd", sv("watch.settings")), ("name", sv(w.name()))]),
                    300.0,
                )
                .await;
            told = truthy(get(&got, "ok")) && truthy(get(&got, "reports"));
        }
        if !st.test && w.risk == "high" && st.actions != 0 && !told {
            let acted: Vec<String> = st
                .log
                .iter()
                .filter(|e| {
                    ["adapter", "script", "llm"].contains(&str_of(get_value(e, "type")).as_str())
                        && str_of(get_value(e, "status")) == "ok"
                })
                .map(|e| str_of(get_value(e, "id")))
                .collect();
            self.notify(&format!(
                "\u{1F534} Watcher {} acted (run {}): {}",
                w.name(),
                st.run_id,
                chars_head(&acted.join("; "), 800)
            ))
            .await;
        }
        if fin == "failed" && !retry {
            let since = lock(&self.st).streak_since.get(w.name()).cloned();
            let streak = self
                .db
                .failed_streak(&self.profile, w.name(), since.as_deref(), false)
                .map_err(store_crash)?;
            if streak >= i64::from(FAILS_BEFORE_FAILING) || (social && self.waiting_too_long(w)) {
                let _ = self
                    .tools(
                        req(vec![
                            ("cmd", sv("watch.status")),
                            ("name", sv(w.name())),
                            ("status", sv("failing")),
                        ]),
                        300.0,
                    )
                    .await;
                let shown = if truthy(&error) {
                    str_of(&error)
                } else {
                    "?".to_owned()
                };
                self.notify(&format!(
                    "\u{26A0}\u{FE0F} Watcher {} failed {} times in a row and is paused. Last error: {}\nResume it with /watcher {} once it's fixed.",
                    w.name(),
                    streak.max(1),
                    chars_head(&shown, 300),
                    w.name()
                ))
                .await;
                lock(&self.st).status_dirty = true;
            }
        }
        Ok(fin)
    }

    fn waiting_too_long(&self, w: &Active) -> bool {
        let since = lock(&self.st).streak_since.get(w.name()).cloned();
        self.db
            .failed_streak(&self.profile, w.name(), since.as_deref(), true)
            .is_ok_and(|n| n >= i64::from(SOCIAL_FAILS))
    }

    pub(crate) fn write_run_file(&self, w: &Active, st: &RunState, status: &str) {
        let result = (|| -> Result<(), String> {
            let d = self.runs_dir.join(w.name()).join(chars_head(&st.run_id, 6));
            std::fs::create_dir_all(&d).map_err(|e| e.to_string())?;
            let ctx = &st.ctx;
            let mut data = req(vec![
                ("run", sv(&st.run_id)),
                ("watcher", sv(w.name())),
                ("hash", sv(&w.spec.hash)),
                ("status", sv(status)),
                ("test", Value::Bool(st.test)),
                ("item", ctx_get(ctx, "item")),
                ("error", ctx_get(ctx, "error")),
                ("llm_calls", Value::int(st.llm_calls)),
                ("actions", Value::int(st.actions)),
                ("steps", Value::List(st.log.clone())),
                (
                    "previews",
                    Value::List(st.previews.iter().map(|p| sv(p)).collect()),
                ),
            ]);
            if w.spec.social() {
                data = self.bare(&data, w);
            }
            let text = pyjson::dumps(
                &Value::Dict(data),
                &DumpOptions {
                    ensure_ascii: false,
                    indent: Some(1),
                    ..DumpOptions::default()
                },
            )
            .map_err(|e| format!("{e:?}"))?;
            std::fs::write(d.join(format!("{}.json", st.run_id)), text).map_err(|e| e.to_string())
        })();
        if let Err(e) = result {
            log::warn!(target: LOG, "[{}] couldn't write run file: {e}", self.profile);
        }
    }

    /// `_bare`: a run of a watcher that reads Instagram/Threads: which steps ran and how long, never what they saw.
    pub(crate) fn bare(&self, data: &Dict, w: &Active) -> Dict {
        let item = match get(data, "item") {
            Value::Dict(d) => d.clone(),
            _ => Dict::new(),
        };
        let mut out = Dict::new();
        for k in [
            "run",
            "watcher",
            "hash",
            "status",
            "test",
            "llm_calls",
            "actions",
        ] {
            set(&mut out, k, get(data, k).clone());
        }
        let mut small = Dict::new();
        for k in ["manual", "owner", "by", "time"] {
            if has(&item, k) {
                set(&mut small, k, get(&item, k).clone());
            }
        }
        set(&mut out, "item", Value::Dict(small));
        let kept = kept_error(w.spec.social(), get(data, "error")).unwrap_or(Value::Null);
        set(&mut out, "error", kept);
        let steps: Vec<Value> = match get(data, "steps") {
            Value::List(l) => l
                .iter()
                .map(|e| {
                    let mut d = Dict::new();
                    for k in ["id", "type", "at", "status", "ms"] {
                        if let Value::Dict(ed) = e
                            && has(ed, k)
                        {
                            set(&mut d, k, get(ed, k).clone());
                        }
                    }
                    Value::Dict(d)
                })
                .collect(),
            _ => Vec::new(),
        };
        set(&mut out, "steps", Value::List(steps));
        out
    }

    /// `run_file(name, run_id)`: a run's file, as `watchers logs` shows it.
    #[must_use]
    pub fn run_file(&self, name: &str, run_id: &str) -> Option<Value> {
        if !is_run_id(run_id) || !watch_spec::consts::NAME_RE.is_full(name).unwrap_or(false) {
            return None;
        }
        let p = self
            .runs_dir
            .join(name)
            .join(chars_head(run_id, 6))
            .join(format!("{run_id}.json"));
        let text = std::fs::read(&p).ok()?;
        let text = String::from_utf8(text).ok()?;
        let data = pyjson::loads(&text).ok()?;
        match (&data, self.watcher(name)) {
            (Value::Dict(d), Some(w)) if w.spec.social() => Some(Value::Dict(self.bare(d, &w))),
            _ => Some(data),
        }
    }

    // --- parked runs ----------------------------------------------------------------------------------

    async fn check_parked(&self) -> Result<(), String> {
        for p in self.db.parked().map_err(|e| e.to_string())? {
            if p.profile != self.profile || lock(&self.st).resuming.contains(&p.run_id) {
                continue;
            }
            let resp = self
                .tools(
                    req(vec![
                        ("cmd", sv("approvals.status")),
                        ("id", Value::int(p.approval)),
                    ]),
                    300.0,
                )
                .await;
            let status: Option<String> = if truthy(get(&resp, "ok")) {
                match get(&resp, "status") {
                    Value::Null => None,
                    v => Some(str_of(v)),
                }
            } else {
                None
            };
            let expired = parse_ts(&p.until).is_none_or(|u| u < now());
            let waiting = matches!(status.as_deref(), None | Some("pending" | "approved"));
            if waiting && !expired {
                continue; // still waiting (approved = executing right now)
            }
            let status = if waiting {
                "expired".to_owned()
            } else {
                status.unwrap_or_default()
            };
            lock(&self.st).resuming.insert(p.run_id.clone());
            let text = if has(&resp, "text") {
                get(&resp, "text").clone()
            } else {
                sv("")
            };
            let result = req(vec![("status", sv(&status)), ("text", text)]);
            let me = self.arc();
            let handle = tokio::spawn(async move { me.resume(p, result).await });
            let mut st = lock(&self.st);
            st.background.retain(|h| !h.is_finished());
            st.background.push(handle);
        }
        Ok(())
    }

    async fn resume(self: Arc<Self>, p: crate::watchdb::Parked, result: Dict) {
        let run_id = p.run_id.clone();
        if let Err(e) = self.resume_inner(&p, result).await {
            match e {
                Stop::Cancelled => {}
                Stop::Crash(m) => {
                    log::error!(target: LOG, "[{}] resuming run {run_id} failed\n{m}", self.profile);
                }
            }
        }
        lock(&self.st).resuming.remove(&run_id);
    }

    async fn resume_inner(&self, p: &crate::watchdb::Parked, result: Dict) -> Result<(), Stop> {
        let saved = match &p.ctx {
            Value::Dict(d) => d.clone(),
            _ => return Err(PyError::type_error("parked context is not a dict").into()),
        };
        let item_id = match get(&saved, "item_id") {
            Value::Int(n) => n.to_i64(),
            _ => None,
        };
        let row = match item_id {
            Some(id) if id != 0 => self.db.item(id).map_err(store_crash)?,
            _ => None,
        };
        let w = self.watcher(&p.name);
        let same = w
            .as_ref()
            .is_some_and(|w| matches!(get(&saved, "hash"), Value::Str(h) if h.as_str() == Some(w.spec.hash.as_str())));
        let Some(w) = w.filter(|_| same) else {
            self.db
                .update_run(
                    &p.run_id,
                    &RunUpdate {
                        status: Some("cancelled".to_owned()),
                        error: Some(Some("the watcher changed while waiting".to_owned())),
                        ..RunUpdate::default()
                    },
                )
                .map_err(store_crash)?;
            if let Some(r) = &row {
                self.db
                    .set_item(r.id, "failed", None)
                    .map_err(store_crash)?;
            }
            self.db.unpark(&p.run_id).map_err(store_crash)?;
            return Ok(());
        };
        let saved_ctx = get(&saved, "ctx").clone();
        let item = ctx_get(&saved_ctx, "item");
        let trigger = match &saved_ctx {
            Value::Dict(d) => match get(d, "run") {
                Value::Dict(r) => str_of(get(r, "trigger")),
                _ => String::new(),
            },
            _ => String::new(),
        };
        let mut st = self
            .new_state(&w, &p.run_id, item, &trigger, false, None)
            .await?;
        st.ctx = saved_ctx;
        st.log = match get(&saved, "log") {
            Value::List(l) => l.clone(),
            _ => Vec::new(),
        };
        st.llm_calls = int_of(get(&saved, "llm"));
        st.actions = int_of(get(&saved, "actions"));
        // Running again before it leaves the parked list, so a crash from here on is seen by `recover`.
        self.db
            .update_run(
                &p.run_id,
                &RunUpdate {
                    status: Some("running".to_owned()),
                    ..RunUpdate::default()
                },
            )
            .map_err(store_crash)?;
        if let Some(r) = &row {
            self.db
                .set_item(r.id, "running", Some(&p.run_id))
                .map_err(store_crash)?;
        }
        self.db.unpark(&p.run_id).map_err(store_crash)?;
        let step = usize::try_from(p.step).unwrap_or(0);
        let resume = Resume { step, result };
        match self.execute(&w, &mut st, step, Some(resume)).await {
            Ok(status) => {
                let wt = lock(&self.st).tasks.get(w.name()).cloned();
                self.finish(&w, &mut st, status, row.as_ref(), wt.as_deref())
                    .await?;
                Ok(())
            }
            Err(Stop::Cancelled) => {
                self.cancelled(&st, row.as_ref().map(|r| r.id));
                Err(Stop::Cancelled)
            }
            Err(e) => Err(e),
        }
    }

    /// `_recover`: runs that were in progress when the bridge stopped.
    pub(crate) async fn recover(&self) -> Result<(), String> {
        for row in self.db.recover().map_err(|e| e.to_string())? {
            if row.profile != self.profile {
                continue;
            }
            self.recover_one(&row).await.map_err(|e| e.to_string())?;
        }
        Ok(())
    }

    async fn recover_one(&self, row: &ItemRow) -> Result<(), crate::error::StoreError> {
        let run = match &row.run_id {
            Some(id) => self.db.run(id)?,
            None => None,
        };
        let audit = self
            .tools(
                req(vec![
                    ("cmd", sv("watch.audit")),
                    ("name", sv(&row.name)),
                    ("limit", Value::int(50)),
                ]),
                300.0,
            )
            .await;
        let wanted = row.run_id.as_deref().map_or(Value::Null, sv);
        let acted: Option<usize> = if truthy(get(&audit, "ok")) {
            Some(match get(&audit, "items") {
                Value::List(l) => l
                    .iter()
                    .filter(|a| matches!(a, Value::Dict(d) if py::eq(get(d, "run"), &wanted)))
                    .count(),
                _ => 0,
            })
        } else {
            None
        };
        // `run["actions"]` is written before every action and before agent steps that can act (whose own actions the
        // keeper can't tie to a run).
        let did = run.as_ref().is_some_and(|r| r.actions.unwrap_or(0) != 0);
        if acted.is_none_or(|n| n != 0) || did {
            if let Some(r) = &run {
                self.db.update_run(
                    &r.id,
                    &RunUpdate {
                        status: Some("maybe".to_owned()),
                        error: Some(Some(
                            "the bridge stopped during this run; an action may have happened"
                                .to_owned(),
                        )),
                        ..RunUpdate::default()
                    },
                )?;
            }
            self.db.set_item(row.id, "failed", None)?;
            let shown = row.run_id.clone().unwrap_or_else(|| "None".to_owned());
            self.notify(&format!(
                "\u{26A0}\u{FE0F} Watcher {}: the bridge restarted during run {shown}; an action may or may not have happened. It won't be repeated automatically (`watchers retry {shown}` in chat if needed).",
                row.name
            ))
            .await;
        } else {
            if let Some(r) = &run {
                self.db.update_run(
                    &r.id,
                    &RunUpdate {
                        status: Some("cancelled".to_owned()),
                        error: Some(Some("restarted before any action".to_owned())),
                        ..RunUpdate::default()
                    },
                )?;
            }
            self.db.requeue(row.id)?;
        }
        Ok(())
    }
}

// ------------------------------------------------------------------------------------------- free helpers

/// The dict inside a value (`Value` has a `Drop`, so it cannot be matched by move).
pub(crate) fn take_dict(mut v: Value) -> Option<Dict> {
    match &mut v {
        Value::Dict(d) => Some(std::mem::take(d)),
        _ => None,
    }
}

/// `t[k]` of a trigger or step (a dict).
pub(crate) fn get_value<'a>(v: &'a Value, k: &str) -> &'a Value {
    match v {
        Value::Dict(d) => get(d, k),
        _ => &py::NULL,
    }
}

fn number(v: &Value) -> f64 {
    match v {
        Value::Int(n) => n.to_f64().unwrap_or(0.0),
        Value::Float(f) => *f,
        Value::Bool(b) => f64::from(u8::from(*b)),
        _ => 0.0,
    }
}

fn int_of(v: &Value) -> i64 {
    match v {
        Value::Int(n) => n.to_i64().unwrap_or(0),
        Value::Bool(b) => i64::from(*b),
        Value::Float(f) => *f as i64,
        _ => 0,
    }
}

/// `ctx.get(k)`.
pub(crate) fn ctx_get(ctx: &Value, k: &str) -> Value {
    get_value(ctx, k).clone()
}

fn has_ctx(ctx: &Value, k: &str) -> bool {
    matches!(ctx, Value::Dict(d) if has(d, k))
}

/// [`Engine::mark_acting`] on a database.
fn mark_acting_on(db: &WatchDb, run_id: &str, actions: i64) -> Result<(), Stop> {
    db.update_run(
        run_id,
        &RunUpdate {
            actions: Some(actions),
            ..RunUpdate::default()
        },
    )
    .map_err(store_crash)
}

fn store_crash(e: crate::error::StoreError) -> Stop {
    Stop::Crash(format!("StoreError: {e}"))
}

/// `_summary`: `id:status` of each step.
pub(crate) fn summary_of(st: &RunState) -> String {
    st.log
        .iter()
        .map(|e| {
            format!(
                "{}:{}",
                str_of(get_value(e, "id")),
                str_of(get_value(e, "status"))
            )
        })
        .collect::<Vec<_>>()
        .join(", ")
}

/// `re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", run_id)`.
fn is_run_id(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 22
        && b.iter().enumerate().all(|(i, c)| match i {
            0..=7 | 9..=14 => c.is_ascii_digit(),
            8 | 15 => *c == b'-',
            _ => c.is_ascii_digit() || (b'a'..=b'f').contains(c),
        })
}

/// `ampi_tools.client.browser_request(payload)`: one JSON line out, one back, all within 75 s. `None` when the service
/// closed the connection without answering (busy, or it refused to start).
async fn browser_request(payload: &Value) -> Option<Dict> {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let path = std::env::var("AMPI_BROWSER_SOCKET")
        .ok()
        .filter(|p| !p.is_empty())
        .unwrap_or_else(|| "/run/ampi-browser.sock".to_owned());
    let deadline = tokio::time::Instant::now() + BROWSE_TIMEOUT;
    let bad = |text: &str| Some(req(vec![("ok", Value::Bool(false)), ("error", sv(text))]));
    let connect = tokio::time::timeout_at(deadline, tokio::net::UnixStream::connect(&path)).await;
    let mut stream = match connect {
        Ok(Ok(s)) => s,
        Ok(Err(e)) => {
            return match e.kind() {
                std::io::ErrorKind::NotFound | std::io::ErrorKind::ConnectionRefused => bad(
                    "the browser isn't installed or running (ampi-browser.socket on the server)",
                ),
                std::io::ErrorKind::PermissionDenied => {
                    bad(&format!("no permission to use {path}"))
                }
                _ => None,
            };
        }
        Err(_) => return bad("the page took too long"),
    };
    let mut line = pyjson::dumps(payload, &DumpOptions::default()).ok()?;
    line.push('\n');
    let talk = async {
        stream.write_all(line.as_bytes()).await?;
        let mut data: Vec<u8> = Vec::new();
        let mut chunk = vec![0u8; 65536];
        loop {
            let n = stream.read(&mut chunk).await?;
            if n == 0 {
                break;
            }
            data.extend_from_slice(&chunk[..n]);
            if chunk[..n].ends_with(b"\n") {
                break;
            }
        }
        Ok::<_, std::io::Error>(data)
    };
    let data = match tokio::time::timeout_at(deadline, talk).await {
        Ok(Ok(d)) => d,
        Ok(Err(_)) => Vec::new(),
        Err(_) => return bad("the page took too long"),
    };
    if data.is_empty() {
        return None;
    }
    match services::parse_reply(&data).and_then(take_dict) {
        Some(d) => Some(d),
        None => bad("the browser sent a broken reply"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_failed_mark_acting_is_a_crash_not_silence() {
        let dir = std::env::temp_dir().join(format!("ampi-mark-acting-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let db = WatchDb::open(
            &dir.join("w.db"),
            Arc::new(channel_telegram::ids::TelegramColumns),
        )
        .unwrap();
        assert!(mark_acting_on(&db, "20251209-123456-0a1b2c", 1).is_ok());
        db.with_connection(|c| {
            c.execute_batch("DROP TABLE wt_runs")?;
            Ok(())
        })
        .unwrap();
        match mark_acting_on(&db, "20251209-123456-0a1b2c", 1) {
            Err(Stop::Crash(m)) => assert!(m.starts_with("StoreError:"), "{m}"),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_run_id_has_the_shape_of_start_run() {
        assert!(is_run_id("20251209-123456-0a1b2c"));
        assert!(!is_run_id("20251209-123456-0a1b2g"));
        assert!(!is_run_id("20251209_123456-0a1b2c"));
        assert!(!is_run_id("20251209-123456-0a1b2c0"));
    }

    #[test]
    fn the_helpers_cut_by_characters() {
        assert_eq!(chars_head("h\u{e9}llo", 2), "h\u{e9}");
        assert_eq!(chars_tail("h\u{e9}llo", 3), "llo");
        assert_eq!(chars_tail("ab", 5), "ab");
    }

    #[test]
    fn an_ordered_map_keeps_python_dict_order() {
        let mut m: OrdMap<i32> = OrdMap::new();
        m.insert("a", 1);
        m.insert("b", 2);
        m.insert("a", 3);
        assert_eq!(
            m.iter().map(|(k, v)| (k.as_str(), *v)).collect::<Vec<_>>(),
            vec![("a", 3), ("b", 2)]
        );
        m.remove("a");
        m.insert("a", 4);
        assert_eq!(
            m.iter().map(|(k, _)| k.as_str()).collect::<Vec<_>>(),
            vec!["b", "a"]
        );
    }
}
