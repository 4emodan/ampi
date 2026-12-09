//! Lets Claude ask the owner, mid-task, for permission to do something its rules don't allow: a port of
//! `src/assistant_bridge/permissions.py` (stage 2c; design `docs/rust/stage2-bridge.md` 5, 11.1, 11.3, 12, S4, S10).
//!
//! Each owner conversation turn gets a run token ([`PermissionBroker::run`]) and the `ampi` MCP server
//! (`permission-mcp`, [`PermissionBroker::mcp_setup`]). When Claude Code wants a tool that is not allowed, that server
//! asks this broker over a Unix socket; the broker shows the owner the exact request with Approve and Reject buttons
//! and answers when they tap one (or denies after [`PERMISSION_TIMEOUT`]).
//!
//! # What 2v wires up
//!
//! * [`AskOwner`] is the one interface to implement (or use [`ChannelOwner`], which implements it over a
//!   [`channel::Channel`] and a closure that appends to the chat log's `Approvals` entry). It sends the prompt with
//!   the `pm:` buttons, edits it, answers the tap and records the outcome.
//! * Taps whose choice id starts with [`choice_id::PREFIX`] go to [`PermissionBroker::handle_press`] (Python's
//!   `handle_callback`); an `Err` from it is what Python's handler raises, to be logged as `message handler failed`.
//! * A run is registered with [`PermissionBroker::run`]; dropping the [`RunGuard`] ends it, and the owner's open
//!   questions of that run are withdrawn.
//! * [`PermissionBroker::bind`] then [`PermissionBroker::serve`] run the socket (Python's `start`).
//! * **Shutdown order** (see [`PermissionBroker::serve`]): stop the pollers; cancel and await the runs (their guards
//!   drop); complete the stop future and await `serve`; then close the channels and the store.
//!
//! # The socket
//!
//! One JSON request line per connection, one JSON reply line, then close (`unix-rpc`'s `Server`). Python has no
//! peer check here (the socket is mode 0700 and the token is the proof), so there is none here. The request is read
//! within 10 s, at most 1 MiB; a request that is too large, too slow, empty, not JSON, or JSON that is not an object
//! is closed without a word (S4). While the owner is asked, the caller is watched with
//! [`DisconnectMode::EofOnly`]: the end of the stream (also the half-close of its write side) withdraws the request;
//! bytes sent after the request are read and ignored. The `permission-mcp` of this repository never half-closes.
//!
//! # Python behaviour reproduced on purpose
//!
//! * The package name pattern `^[a-z0-9][a-z0-9.+-]{0,62}$` is matched with `re.match`, whose `$` also matches before
//!   a final `\n`: `"vim\n"` is accepted ([`valid_package`]).
//! * `plan["new"]` is iterated as Python iterates it: a string yields its characters, a dict its keys, anything that
//!   cannot be iterated is a `TypeError` (the connection is closed without a reply, the error is logged).
//! * Non-string request fields go through `str()` (their `repr`): `{"command": 5}` shows `5`, `None` shows `None`.
//! * A request is shown to the owner only when `claude`'s run is registered; a run that ended is "not a running task".
//! * The three-requests-per-run limit consumes a request number (`#N`) even for the refused one.
//! * After a run goes away the message of the open question is edited to `Withdrawn (the task ended).` in the
//!   background, after the connection has closed (Python's cancelled task finishes its clean-up on its own).
//! * An install that was cancelled (the caller went away) leaves the question in the table, as Python does.
//! * The reply is built as a Python value and written with `pyjson::dumps`: the bytes are Python's (`, ` and `: `,
//!   `\uXXXX`), written as they are (`Reply::Raw`).
//!
//! The request is parsed with `pyjson` from the raw line (the `Server` runs with `raw_requests`), so what
//! `json.loads` accepts is accepted.

use std::collections::{BTreeSet, HashMap};
use std::future::Future;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use channel::{
    ButtonPress, Channel, ChannelError, Choice, ChoiceId, Content, ConvKey, ConvKind, ErrorKind,
    Fut, MessageRef, PressId, fallback_main,
};
use permission_mcp::pytypes::{dict_of, get, py_str, to_mapped, truthy, unmap};
use permission_mcp::utf8::decode_json_bytes;
use pyjson::{Dict, DumpOptions, PyStr, Value};
use tokio::sync::{oneshot, watch};
use unix_rpc::Limits;
use unix_rpc::server::{DisconnectMode, Reply, Request, Server};

use crate::choice_id::{self, IntKey};
use crate::clock::random16;
use crate::error::StoreError;
use crate::runner::CancelToken;
use crate::services::{self, ServiceError};

/// Python's logger name (`logging.getLogger(__name__)` of `assistant_bridge/permissions.py`).
const LOG: &str = "assistant_bridge.permissions";

/// Seconds the owner has to answer; then the request is denied.
pub const PERMISSION_TIMEOUT: f64 = 600.0;
/// Open questions one run may have at a time.
pub const MAX_PENDING_PER_RUN: usize = 3;
/// Characters of a request shown; longer commands are refused instead of cut.
pub const MAX_SHOWN: usize = 3000;
/// Most packages in one request.
pub const MAX_PACKAGES: usize = 10;
/// Seconds the installer may take.
pub const INSTALL_TIMEOUT: f64 = 1200.0;
/// Seconds the package plan may take (`self.ask(self.pkg_socket, {"cmd": "plan", ...}, timeout=180)`).
pub const PLAN_TIMEOUT: Duration = Duration::from_secs(180);
/// The most one request may be (`start_unix_server(..., limit=1024 * 1024)`).
pub const MAX_REQUEST: usize = 1024 * 1024;
/// Time allowed for the request to arrive (`asyncio.wait_for(reader.readline(), 10)`).
pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);

/// The name of the MCP server's binary, next to the bridge's own.
pub const MCP_BINARY: &str = "permission-mcp";

pub use pytext::strs::visible;

// --- what the owner is asked ------------------------------------------------------------------------------------

/// What the broker needs from the owner's side. 2v implements it with the channel ([`ChannelOwner`] does).
///
/// Python wrote straight to `bot.api` (`send_buttons`, `edit_message_text`, `answer_callback_query`) and to
/// `chatlog`; this is those four calls and the two questions about identity that the press check needs.
pub trait AskOwner: Send + Sync {
    /// The owner's own conversation (`owner_chat_id`, main conversation): where a request is shown when the run has
    /// no topic of its own, and the chat a tap must come from.
    fn owner(&self) -> ConvKey;

    /// Whether two conversations are in the same chat (Python compares only `chat.id`, not the topic).
    fn same_chat(&self, a: &ConvKey, b: &ConvKey) -> bool;

    /// Shows `text` (plain, no formatting, no link preview) with `rows` of buttons in `to`: exactly one message
    /// (`Channel::send_choices` with `Content::Plain`). The broker retries once in the owner's main conversation
    /// when the topic is refused ([`fallback_main`]).
    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        text: &'a str,
        rows: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<MessageRef, ChannelError>>;

    /// Replaces the text of a message and removes its buttons (`edit_message_text` without a keyboard).
    fn edit<'a>(&'a self, at: &'a MessageRef, text: &'a str) -> Fut<'a, Result<(), ChannelError>>;

    /// Answers a tap, with a short notice or none. Failures are ignored by the implementation (Python suppresses
    /// them).
    fn answer_press<'a>(&'a self, press: &'a PressId, text: Option<&'a str>) -> Fut<'a, ()>;

    /// Appends an outcome to the owner's main conversation log as the `Approvals` entry
    /// (`chatlog.append(conversation_dir(workspace, owner_chat_id, 0, None, None), "Approvals", text)`). Never
    /// fails.
    fn record<'a>(&'a self, text: &'a str) -> Fut<'a, ()>;
}

/// An [`AskOwner`] over a [`Channel`] (the owner's primary channel) and a function that writes the `Approvals`
/// chat-log entry.
pub struct ChannelOwner {
    channel: Arc<dyn Channel>,
    log: Box<dyn Fn(&str) + Send + Sync>,
}

impl ChannelOwner {
    /// `log` appends the text to the owner's main chat log under `Approvals`; it is called inline, so it should
    /// not block for long (Python's `chatlog.append` is a short synchronous file write too).
    #[must_use]
    pub fn new(channel: Arc<dyn Channel>, log: impl Fn(&str) + Send + Sync + 'static) -> Self {
        Self {
            channel,
            log: Box::new(log),
        }
    }
}

impl AskOwner for ChannelOwner {
    fn owner(&self) -> ConvKey {
        self.channel.owner_conversation()
    }

    fn same_chat(&self, a: &ConvKey, b: &ConvKey) -> bool {
        // The channel's own ids: the first half is the chat.
        a.native().0 == b.native().0
    }

    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        text: &'a str,
        rows: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<MessageRef, ChannelError>> {
        Box::pin(async move {
            self.channel
                .send_choices(to, Content::Plain(text.to_owned()), rows)
                .await
                .map(|sent| sent.at)
        })
    }

    fn edit<'a>(&'a self, at: &'a MessageRef, text: &'a str) -> Fut<'a, Result<(), ChannelError>> {
        self.channel.edit(at, text, None)
    }

    fn answer_press<'a>(&'a self, press: &'a PressId, text: Option<&'a str>) -> Fut<'a, ()> {
        Box::pin(async move {
            let _ = self.channel.answer_press(press, text).await;
        })
    }

    fn record<'a>(&'a self, text: &'a str) -> Fut<'a, ()> {
        Box::pin(async move { (self.log)(text) })
    }
}

// --- pure parts -------------------------------------------------------------------------------------------------

/// `describe` (`permissions.py:61`): what the owner is asked to approve, in full; `None` if it is too long to show.
///
/// # Errors
/// What `json.dumps` raises (an integer of more than 4300 digits, nesting too deep).
pub fn describe(tool: &str, tool_input: &Dict) -> Result<Option<String>, pyjson::DumpError> {
    let tool = visible(tool);
    let dump = |d: &Dict| {
        let opts = DumpOptions {
            ensure_ascii: false,
            indent: Some(1),
            ..DumpOptions::default()
        };
        pyjson::dumps(&Value::Dict(d.clone()), &opts)
    };
    if tool == "Bash" {
        let command = visible(&str_of(tool_input, "command"));
        let why = visible(&str_of(tool_input, "description"));
        let mut text = format!("Run a command:\n\n{command}");
        if !why.is_empty() {
            text.push_str(&format!("\n\n({why})"));
        }
        return Ok((command.chars().count() <= MAX_SHOWN).then_some(text));
    }
    if matches!(
        tool.as_str(),
        "Write" | "Edit" | "MultiEdit" | "NotebookEdit"
    ) {
        let path = ["file_path", "notebook_path"]
            .iter()
            .find_map(|k| get(tool_input, k).filter(|v| truthy(v)))
            .map_or_else(String::new, |v| lossy(&py_str(v)));
        let mut rest = tool_input.clone();
        rest.shift_remove(&PyStr::from("file_path"));
        rest.shift_remove(&PyStr::from("notebook_path"));
        let body = visible(&dump(&rest)?);
        let path = visible(&path);
        return Ok((body.chars().count() <= MAX_SHOWN)
            .then(|| format!("{tool} the file {path}:\n\n{body}")));
    }
    let body = visible(&dump(tool_input)?);
    Ok((body.chars().count() <= MAX_SHOWN).then(|| format!("Use {tool}:\n\n{body}")))
}

/// `str(d.get(key, ""))`.
fn str_of(d: &Dict, key: &str) -> String {
    get(d, key).map_or_else(String::new, |v| lossy(&py_str(v)))
}

fn lossy(s: &PyStr) -> String {
    s.to_string_lossy().into_owned()
}

/// `PACKAGE_RE.match(p)` with `^[a-z0-9][a-z0-9.+-]{0,62}$`: ASCII only, 1 to 63 characters, and (as `$` does in
/// Python) one `\n` may follow.
#[must_use]
pub fn valid_package(p: &str) -> bool {
    let body = p.strip_suffix('\n').unwrap_or(p);
    let b = body.as_bytes();
    (1..=63).contains(&b.len())
        && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
        && b[1..].iter().all(|c| {
            c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'.' | b'+' | b'-')
        })
}

/// The question for the owner about installing packages (`permissions.py:224-228`).
#[must_use]
pub fn package_question(packages: &[String], new: &[String], reason: &str) -> String {
    let extra: Vec<&String> = new.iter().filter(|p| !packages.contains(p)).collect();
    let mut what = format!("Install Ubuntu packages (apt):\n\n{}", packages.join(" "));
    if !extra.is_empty() {
        let mut shown = extra
            .iter()
            .take(40)
            .map(|s| s.as_str())
            .collect::<Vec<_>>()
            .join(" ");
        if extra.len() > 40 {
            shown.push_str(&format!(" \u{2026} (+{})", extra.len() - 40));
        }
        what.push_str(&format!(
            "\n\nThis also adds {} other package(s): {shown}",
            extra.len()
        ));
    }
    let why: String = visible(reason).chars().take(500).collect();
    let why = if why.is_empty() {
        "(no reason given)".to_owned()
    } else {
        why
    };
    what.push_str(&format!("\n\nWhy: {why}"));
    what
}

/// `[p for p in plan.get("new", []) if isinstance(p, str)]`, iterating as Python does. `Err` is the `TypeError`.
fn new_packages(plan: &Dict) -> Result<Vec<String>, String> {
    match get(plan, "new") {
        None => Ok(Vec::new()),
        Some(Value::List(l)) => Ok(l
            .iter()
            .filter_map(|v| match v {
                Value::Str(s) => Some(lossy(s)),
                _ => None,
            })
            .collect()),
        Some(Value::Str(s)) => Ok(lossy(s).chars().map(String::from).collect()),
        Some(Value::Dict(d)) => Ok(d.keys().map(lossy).collect()),
        Some(v) => Err(format!(
            "TypeError: '{}' object is not iterable",
            v.type_name()
        )),
    }
}

/// The directory the bridge's own binary is in, plus [`MCP_BINARY`]: where `permission-mcp` is, in the install
/// directory (`/usr/local/lib/ampi-bridge/`, S8) and in a cargo target directory alike. It is not checked to exist.
///
/// # Errors
/// `std::env::current_exe` failed.
pub fn permission_mcp_path() -> io::Result<PathBuf> {
    let exe = std::env::current_exe()?;
    Ok(exe.with_file_name(MCP_BINARY))
}

// --- state ----------------------------------------------------------------------------------------------------

/// One Claude run (`Run`): where its requests come from and which of them are open.
struct RunInfo {
    label: String,
    outside_content: bool,
    /// Where its requests are shown: its topic in the owner's private chat, or the main conversation.
    show_in: ConvKey,
    pending: Mutex<BTreeSet<u64>>,
}

/// One open question (`Pending`).
struct Pending {
    nonce: String,
    text: String,
    message: MessageRef,
    /// The answer: `Some(true)` approved, `Some(false)` rejected, `None` withdrawn. Taken when set.
    tx: Option<oneshot::Sender<Option<bool>>>,
}

struct State {
    runs: HashMap<String, Arc<RunInfo>>,
    pending: HashMap<u64, Pending>,
    next: u64,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The registration of one run. Dropping it ends the run: its open questions are withdrawn.
pub struct RunGuard {
    broker: Arc<PermissionBroker>,
    token: String,
}

impl RunGuard {
    /// The token that goes into the MCP config (`AMPI_RUN`).
    #[must_use]
    pub fn token(&self) -> &str {
        &self.token
    }
}

impl Drop for RunGuard {
    fn drop(&mut self) {
        self.broker.end_run(&self.token);
    }
}

/// How a job stops short of a reply.
#[derive(Debug)]
enum JobEnd {
    /// The caller went away (Python's `CancelledError`).
    Cancelled,
    /// An exception: logged, connection closed without a reply.
    Failed(String),
}

enum Prepared {
    Reply(Value),
    Close,
    Job(Job),
}

enum Job {
    Permission {
        run: Arc<RunInfo>,
        what: String,
    },
    Packages {
        run: Arc<RunInfo>,
        packages: Vec<String>,
        reason: String,
    },
}

fn reply(pairs: &[(&str, Value)]) -> Value {
    let mut d = Dict::new();
    for (k, v) in pairs {
        d.insert(PyStr::from(*k), v.clone());
    }
    Value::Dict(d)
}

fn denied(key: &str, text: &str) -> Value {
    reply(&[("allow", Value::Bool(false)), (key, Value::str(text))])
}

fn not_ok(text: &str) -> Value {
    reply(&[("ok", Value::Bool(false)), ("text", Value::str(text))])
}

// --- the Server-facing glue (the only code that knows the shape of `unix_rpc::server::Request` and `Reply`) -----

/// `json.loads(line)` and `isinstance(req, dict)`: the request as the Python dict. `None` closes the connection
/// without a word (not JSON, not an object). The `Server` runs in `raw_requests` mode, so the bytes are exactly
/// what `readline()` returned (without its `\n`): UTF-8 with or without a BOM, lone surrogate escapes, `NaN`, big
/// integers and Python's nesting limit all as `json.loads` takes them. (UTF-16 and UTF-32 are refused, as
/// `permission_mcp::utf8` does; `permission-mcp` never sends them.)
fn request_dict(req: &Request) -> Option<Dict> {
    let text = decode_json_bytes(&req.raw).ok()?;
    let (mapped, had_surrogate) = to_mapped(&text);
    let mut v = pyjson::loads(&mapped).ok()?;
    if had_surrogate {
        unmap(&mut v);
    }
    match v {
        Value::Dict(ref d) => Some(d.clone()),
        _ => None,
    }
}

/// `json.dumps(reply, ensure_ascii=True).encode() + b"\n"`, written as it is.
fn wire(v: &Value) -> Reply {
    match pyjson::dumps(v, &DumpOptions::default()) {
        Ok(mut text) => {
            text.push('\n');
            Reply::Raw(text.into_bytes())
        }
        Err(e) => {
            // (`log.exception`: the message, then the traceback; here the error)
            log::error!(target: LOG, "permission request failed\n{e}");
            Reply::Close
        }
    }
}

/// Runs `fut` unless the caller has gone first.
async fn cancellable<T>(
    cancel: &channel::Cancel,
    fut: impl Future<Output = T>,
) -> Result<T, JobEnd> {
    tokio::select! {
        biased;
        () = cancel.cancelled() => Err(JobEnd::Cancelled),
        v = fut => Ok(v),
    }
}

fn token_hex(bytes: usize) -> Result<String, StoreError> {
    let r = random16()?;
    Ok(r.iter().take(bytes).map(|b| format!("{b:02x}")).collect())
}

/// The permission broker (`PermissionBroker`).
pub struct PermissionBroker {
    owner: Arc<dyn AskOwner>,
    path: PathBuf,
    pkg_socket: Option<String>,
    timeout: f64,
    state: Mutex<State>,
    /// Set when the socket is told to stop: every open question is withdrawn (see [`PermissionBroker::serve`]).
    stopping: CancelToken,
    /// How many request jobs are running, clean-up included.
    jobs: Arc<watch::Sender<usize>>,
}

/// One running request job; counted until its clean-up is done.
struct JobGuard(Arc<watch::Sender<usize>>);

impl Drop for JobGuard {
    fn drop(&mut self) {
        self.0.send_modify(|n| *n = n.saturating_sub(1));
    }
}

/// How long [`PermissionBroker::serve`] waits at its end for the clean-up of the questions it withdraws (an edit of a
/// message, a line of the chat log). Python has no such wait: nothing is awaited at teardown but what the event loop
/// still runs. The same time is allowed to each connection and to all of them together.
pub const SHUTDOWN_GRACE: Duration = Duration::from_secs(5);

impl PermissionBroker {
    /// `path` is the socket to listen at; `pkg_socket` the package installer's (`None` or empty: installs are not
    /// set up); `timeout` the seconds the owner has to answer ([`PERMISSION_TIMEOUT`]).
    #[must_use]
    pub fn new(
        owner: Arc<dyn AskOwner>,
        path: PathBuf,
        pkg_socket: Option<String>,
        timeout: f64,
    ) -> Arc<Self> {
        Arc::new(Self {
            owner,
            path,
            pkg_socket: pkg_socket.filter(|p| !p.is_empty()),
            timeout,
            state: Mutex::new(State {
                runs: HashMap::new(),
                pending: HashMap::new(),
                next: 1,
            }),
            stopping: CancelToken::new(),
            jobs: Arc::new(watch::channel(0).0),
        })
    }

    // --- lifecycle ---------------------------------------------------------------------------------------------

    /// `start`, the first half: removes whatever is at the socket path (any file; only a missing one is no error),
    /// binds the socket with mode 0700 (Python's umask 0o077: only the assistant user, which `claude` runs as, can
    /// connect). The umask is process-wide while binding: call it at start, before other threads create files.
    ///
    /// # Errors
    /// Removing the old file or binding failed.
    pub fn bind(&self) -> io::Result<Server> {
        match std::fs::remove_file(&self.path) {
            Ok(()) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
        }
        let limits = Limits {
            max_request: MAX_REQUEST,
            max_reply: MAX_REQUEST,
            connect_timeout: REQUEST_TIMEOUT,
            request_timeout: REQUEST_TIMEOUT,
            reply_timeout: REQUEST_TIMEOUT,
            write_timeout: REQUEST_TIMEOUT,
        };
        Server::bind(&self.path, 0o700, limits).map(Server::raw_requests)
    }

    /// `start`, the second half, and the end of the bridge: serves the socket until `stop` completes.
    ///
    /// **What stop does** (Python: nothing in `close()`, which `main.py` never calls; the event loop's teardown
    /// cancels the connection handlers, and each cancelled `_ask_owner` withdraws its question). Here, when `stop`
    /// completes: no new connection is taken; every connection that waits for the owner is closed **without a reply**
    /// (a cancelled handler writes nothing), and its question is withdrawn: the chat log gets the `Approvals` line
    /// `... ⏹ Withdrawn (the task ended).` and the message is edited to say so. `serve` returns after that clean-up
    /// (at most [`SHUTDOWN_GRACE`] for it), so the owner's channel must still be open when `stop` fires. The questions
    /// of runs that were ended before (their [`RunGuard`] dropped) are already withdrawn and their callers were told
    /// "No answer from the owner ... or the task ended" (when still connected), as Python does at `/cancel`.
    ///
    /// The order for the bridge's shutdown: stop the pollers; cancel and await the runs (children stopped, run guards
    /// dropped); complete `stop` and await `serve`; only then close the channels and the store.
    ///
    /// # Errors
    /// The listener could not be used.
    pub async fn serve(
        self: &Arc<Self>,
        server: Server,
        stop: impl Future<Output = ()>,
    ) -> io::Result<()> {
        let me = Arc::clone(self);
        let signal = Arc::clone(self);
        let stop = async move {
            stop.await;
            signal.stopping.cancel();
        };
        let result = server
            .serve(
                DisconnectMode::EofOnly,
                move |req, gone| {
                    let me = Arc::clone(&me);
                    async move { me.handle(req, gone).await }
                },
                stop,
            )
            .await;
        // The questions of connections that had gone already are cleaned up by tasks of their own.
        self.drain(SHUTDOWN_GRACE).await;
        result
    }

    /// Waits until no request job is running any more (their clean-up is done), at most `grace`.
    pub async fn drain(&self, grace: Duration) {
        let mut rx = self.jobs.subscribe();
        let _ = tokio::time::timeout(grace, rx.wait_for(|n| *n == 0)).await;
    }

    /// `run`: registers one Claude run. `label` is where the request comes from (`private chat`, `group "Clipboard"`),
    /// `outside_content` whether the run handles text written by others (a group), `show_in` the conversation its
    /// requests are shown in (its topic in the owner's private chat; the owner's main conversation when it has
    /// none).
    ///
    /// # Errors
    /// The system has no randomness.
    pub fn run(
        self: &Arc<Self>,
        label: &str,
        outside_content: bool,
        show_in: ConvKey,
    ) -> Result<RunGuard, StoreError> {
        let token = token_hex(16)?;
        let info = Arc::new(RunInfo {
            label: label.to_owned(),
            outside_content,
            show_in,
            pending: Mutex::new(BTreeSet::new()),
        });
        lock(&self.state).runs.insert(token.clone(), info);
        Ok(RunGuard {
            broker: Arc::clone(self),
            token,
        })
    }

    fn end_run(&self, token: &str) {
        let mut st = lock(&self.state);
        let Some(run) = st.runs.remove(token) else {
            return;
        };
        let open: Vec<u64> = lock(&run.pending).iter().copied().collect();
        for pid in open {
            if let Some(tx) = st.pending.get_mut(&pid).and_then(|p| p.tx.take()) {
                let _ = tx.send(None);
            }
        }
    }

    /// `mcp_setup`: the `claude` arguments and the environment that give a run the permission tool. `command` is the
    /// absolute path of the `permission-mcp` binary ([`permission_mcp_path`]); the Rust server needs no arguments
    /// where the Python one ran `-I -m assistant_bridge.permission_mcp`.
    #[must_use]
    pub fn mcp_setup(&self, token: &str, command: &str) -> (Vec<String>, Vec<(String, String)>) {
        let dict = |pairs: Vec<(&str, Value)>| {
            let mut d = Dict::new();
            for (k, v) in pairs {
                d.insert(PyStr::from(k), v);
            }
            Value::Dict(d)
        };
        let env = dict(vec![
            (
                "AMPI_PERMISSION_SOCKET",
                Value::str(&self.path.to_string_lossy()),
            ),
            ("AMPI_RUN", Value::str(token)),
        ]);
        let config = dict(vec![(
            "mcpServers",
            dict(vec![(
                "ampi",
                dict(vec![
                    ("command", Value::str(command)),
                    ("args", Value::List(Vec::new())),
                    ("env", env),
                ]),
            )]),
        )]);
        let text = pyjson::dumps(&config, &DumpOptions::default()).unwrap_or_default();
        let args = vec![
            "--mcp-config".to_owned(),
            text,
            "--permission-prompt-tool".to_owned(),
            "mcp__ampi__approve".to_owned(),
        ];
        // Claude waits for the owner's answer inside the MCP call; don't let it give up first.
        let millis = ((self.timeout + INSTALL_TIMEOUT + 120.0) * 1000.0) as i64;
        (
            args,
            vec![("MCP_TOOL_TIMEOUT".to_owned(), millis.to_string())],
        )
    }

    /// The path of the socket ([`PermissionBroker::bind`] binds it).
    #[must_use]
    pub fn socket_path(&self) -> &Path {
        &self.path
    }

    // --- requests from the runs ----------------------------------------------------------------------------------

    /// One connection: the request is parsed already; answer it, or close.
    async fn handle(self: Arc<Self>, req: Request, gone: unix_rpc::server::Disconnect) -> Reply {
        let Some(dict) = request_dict(&req) else {
            return Reply::Close;
        };
        let job = match self.prepare(&dict) {
            Prepared::Reply(v) => return wire(&v),
            Prepared::Close => return Reply::Close,
            Prepared::Job(job) => job,
        };
        // If the run goes away (/cancel, timeout), its MCP server dies and the connection closes: withdraw the
        // request then. The job is a task of its own so that its clean-up outlives this connection.
        let (handle, cancel) = channel::cancel_pair();
        let me = Arc::clone(&self);
        self.jobs.send_modify(|n| *n += 1);
        let live = JobGuard(Arc::clone(&self.jobs));
        let mut task = tokio::spawn(async move {
            let _live = live;
            me.run_job(job, cancel).await
        });
        tokio::select! {
            biased;
            done = &mut task => match done {
                Ok(Ok(v)) => wire(&v),
                Ok(Err(JobEnd::Cancelled)) => Reply::Close,
                Ok(Err(JobEnd::Failed(e))) => {
                    log::error!(target: LOG, "permission request failed\n{e}");
                    Reply::Close
                }
                Err(e) => {
                    log::error!(target: LOG, "permission request failed\n{e}");
                    Reply::Close
                }
            },
            () = gone.gone() => {
                handle.cancel();
                Reply::Close
            }
            () = self.stopping.cancelled() => {
                // the cancelled handler: its question is withdrawn, nothing is written
                handle.cancel();
                let _ = tokio::time::timeout(SHUTDOWN_GRACE, &mut task).await;
                Reply::Close
            }
        }
    }

    /// `dispatch`, up to the first thing that waits: everything that Python answers without an `await`.
    fn prepare(&self, req: &Dict) -> Prepared {
        let run = match get(req, "run") {
            Some(Value::Str(t)) => t
                .as_str()
                .and_then(|t| lock(&self.state).runs.get(t).cloned()),
            _ => None,
        };
        let Some(run) = run else {
            return Prepared::Reply(denied(
                "error",
                "This request doesn't come from a running task; ignored.",
            ));
        };
        let cmd = match get(req, "cmd") {
            Some(Value::Str(s)) => s.as_str(),
            _ => None,
        };
        match cmd {
            Some("permission") => {
                let empty = Dict::new();
                let tool_input = match get(req, "input") {
                    Some(Value::Dict(d)) => d,
                    _ => &empty,
                };
                let tool = get(req, "tool").map_or_else(String::new, |v| lossy(&py_str(v)));
                match describe(&tool, tool_input) {
                    Ok(Some(what)) => Prepared::Job(Job::Permission { run, what }),
                    Ok(None) => Prepared::Reply(denied(
                        "message",
                        "Too long to show the owner. Put the code in a script file in your workspace and run that \
                         instead.",
                    )),
                    Err(e) => {
                        log::error!(target: LOG, "permission request failed\n{e}");
                        Prepared::Close
                    }
                }
            }
            Some("packages") => {
                let reason = get(req, "reason").map_or_else(String::new, |v| lossy(&py_str(v)));
                self.prepare_packages(run, get(req, "packages"), reason)
            }
            _ => Prepared::Reply(denied("error", "unknown request")),
        }
    }

    fn prepare_packages(
        &self,
        run: Arc<RunInfo>,
        packages: Option<&Value>,
        reason: String,
    ) -> Prepared {
        let names: Option<Vec<String>> = match packages {
            Some(Value::List(l)) if (1..=MAX_PACKAGES).contains(&l.len()) => l
                .iter()
                .map(|v| match v {
                    Value::Str(s) => s.as_str().filter(|s| valid_package(s)).map(str::to_owned),
                    _ => None,
                })
                .collect(),
            _ => None,
        };
        let Some(packages) = names else {
            return Prepared::Reply(not_ok(&format!(
                "Give 1-{MAX_PACKAGES} Ubuntu package names (lowercase, e.g. librsvg2-bin)."
            )));
        };
        if self.pkg_socket.is_none() {
            return Prepared::Reply(not_ok(
                "System package installs aren't set up on this server; ask the owner.",
            ));
        }
        Prepared::Job(Job::Packages {
            run,
            packages,
            reason,
        })
    }

    async fn run_job(&self, job: Job, cancel: channel::Cancel) -> Result<Value, JobEnd> {
        match job {
            Job::Permission { run, what } => self.permission(&run, &what, &cancel).await,
            Job::Packages {
                run,
                packages,
                reason,
            } => self.packages(&run, &packages, &reason, &cancel).await,
        }
    }

    async fn permission(
        &self,
        run: &Arc<RunInfo>,
        what: &str,
        cancel: &channel::Cancel,
    ) -> Result<Value, JobEnd> {
        let (answer, pid) = self.ask_owner(run, what, cancel).await?;
        Ok(match answer {
            Some(true) => {
                self.finish(pid, "\u{2705} Allowed", false).await;
                reply(&[("allow", Value::Bool(true))])
            }
            Some(false) => denied(
                "message",
                "The owner rejected this. Don't retry it; ask them in your reply if you need it.",
            ),
            None => denied(
                "message",
                "No answer from the owner (they didn't reply in time, or the task ended). Don't retry; say in \
                 your reply what you need.",
            ),
        })
    }

    async fn packages(
        &self,
        run: &Arc<RunInfo>,
        packages: &[String],
        reason: &str,
        cancel: &channel::Cancel,
    ) -> Result<Value, JobEnd> {
        let Some(sock) = self.pkg_socket.as_deref() else {
            return Ok(not_ok(
                "System package installs aren't set up on this server; ask the owner.",
            ));
        };
        // `{"cmd": "plan", "packages": packages}`: the names as the owner's tool sent them (a final `\n` included)
        let package_list = Value::List(packages.iter().map(|p| Value::str(p)).collect());
        let plan_request = dict_of(vec![
            ("cmd", Value::str("plan")),
            ("packages", package_list.clone()),
        ]);
        let sock = Path::new(sock);
        let plan = match cancellable(cancel, services::ask(sock, &plan_request, PLAN_TIMEOUT))
            .await?
        {
            Ok(plan) => plan,
            Err(e) => {
                return Ok(not_ok(&format!(
                    "The package installer isn't reachable ({e}); ask the owner to check ampi-pkg."
                )));
            }
        };
        if !get(&plan, "ok").is_some_and(truthy) {
            let error =
                get(&plan, "error").map_or_else(|| "failed".to_owned(), |v| lossy(&py_str(v)));
            return Ok(not_ok(&format!("apt can't install that: {error}")));
        }
        let new = new_packages(&plan).map_err(JobEnd::Failed)?;
        if new.is_empty() {
            return Ok(reply(&[
                ("ok", Value::Bool(true)),
                ("text", Value::str("Already installed; nothing to do.")),
            ]));
        }
        let what = package_question(packages, &new, reason);
        let (answer, pid) = self.ask_owner(run, &what, cancel).await?;
        if answer != Some(true) {
            return Ok(not_ok(if answer == Some(false) {
                "The owner didn't approve the install."
            } else {
                "No answer from the owner; nothing was installed."
            }));
        }
        self.finish(pid, "\u{23f3} Installing\u{2026}", true).await;
        let install_request = dict_of(vec![
            ("cmd", Value::str("install")),
            ("packages", package_list),
        ]);
        let install = cancellable(
            cancel,
            services::ask(
                sock,
                &install_request,
                Duration::from_secs_f64(INSTALL_TIMEOUT),
            ),
        )
        .await?;
        let result: Result<Dict, String> = match install {
            Ok(d) => Ok(d),
            Err(e @ ServiceError::Unavailable(_)) => Err(format!("installer not reachable ({e})")),
            Err(e) => Err(format!(
                "no answer from the installer ({e}); check with `dpkg -l` whether it worked"
            )),
        };
        let (ok, error) = match &result {
            Ok(d) => (
                get(d, "ok").is_some_and(truthy),
                get(d, "error").map(py_str),
            ),
            Err(text) => (false, Some(PyStr::from(text.as_str()))),
        };
        if ok {
            self.finish(pid, "\u{2705} Installed", false).await;
            return Ok(reply(&[
                ("ok", Value::Bool(true)),
                (
                    "text",
                    Value::str(&format!("Installed: {}", packages.join(" "))),
                ),
            ]));
        }
        let shown: String = error
            .as_ref()
            .map(lossy)
            .unwrap_or_default()
            .chars()
            .take(600)
            .collect();
        self.finish(
            pid,
            &format!("\u{26a0}\u{fe0f} Install failed: {shown}"),
            false,
        )
        .await;
        let error = error.as_ref().map_or_else(|| "failed".to_owned(), lossy);
        Ok(not_ok(&format!("Install failed: {error}")))
    }

    // --- asking the owner ----------------------------------------------------------------------------------------

    /// `_ask_owner`: `(Some(true)` approved, `Some(false)` rejected, `None` no answer, withdrawn or could not be
    /// asked; and the request id). `Err` only when the caller went away.
    async fn ask_owner(
        &self,
        run: &Arc<RunInfo>,
        what: &str,
        cancel: &channel::Cancel,
    ) -> Result<(Option<bool>, u64), JobEnd> {
        let pid = {
            let mut st = lock(&self.state);
            let pid = st.next;
            st.next += 1;
            pid
        };
        if lock(&run.pending).len() >= MAX_PENDING_PER_RUN {
            return Ok((None, pid));
        }
        let mut text = format!(
            "\u{1f510} Ampi asks permission (#{pid}, from the {})\n\n{what}",
            run.label
        );
        if run.outside_content {
            text.push_str(
                "\n\n\u{26a0}\u{fe0f} This task handles messages written by others; make sure this is something \
                 you actually want.",
            );
        }
        let nonce = token_hex(8).map_err(|e| JobEnd::Failed(e.to_string()))?;
        let rows = [vec![
            Choice::new(choice_id::build(pid, &nonce, true), "\u{2705} Approve"),
            Choice::new(choice_id::build(pid, &nonce, false), "\u{274c} Reject"),
        ]];
        let sent = match cancellable(cancel, self.send(run, &text, &rows)).await? {
            Ok(at) => at,
            Err(e) => {
                log::warn!(target: LOG, "could not show permission request #{pid}: {e}");
                return Ok((None, pid));
            }
        };
        let (tx, mut rx) = oneshot::channel();
        lock(&self.state).pending.insert(
            pid,
            Pending {
                nonce,
                text,
                message: sent,
                tx: Some(tx),
            },
        );
        lock(&run.pending).insert(pid);
        let wait = Duration::try_from_secs_f64(self.timeout).unwrap_or(Duration::ZERO);
        let mut answer = None;
        let mut gone = false;
        tokio::select! {
            biased;
            () = cancel.cancelled() => gone = true,
            r = tokio::time::timeout(wait, &mut rx) => match r {
                Ok(Ok(v)) => answer = v,
                Ok(Err(_)) => {}
                Err(_) => {
                    let minutes = (self.timeout / 60.0).floor() as i64;
                    self.finish(pid, &format!("\u{231b} No answer in {minutes} min; not allowed."), false)
                        .await;
                }
            },
        }
        if gone {
            self.finish(pid, "\u{23f9} Withdrawn (the task ended).", false)
                .await;
        }
        lock(&run.pending).remove(&pid);
        if gone {
            return Err(JobEnd::Cancelled);
        }
        let still_open = lock(&self.state).pending.contains_key(&pid);
        if answer.is_none() && still_open {
            self.finish(pid, "\u{23f9} Withdrawn (the task ended).", false)
                .await;
        } else if answer == Some(false) {
            self.finish(pid, "\u{274c} Rejected", false).await;
        }
        Ok((answer, pid))
    }

    /// `_send`: in the run's topic; the main conversation if Telegram refuses it (the topic was deleted).
    async fn send(
        &self,
        run: &RunInfo,
        text: &str,
        rows: &[Vec<Choice>],
    ) -> Result<MessageRef, ChannelError> {
        fallback_main(&run.show_in, |to| async move {
            let r = self.owner.send_choices(&to, text, rows).await;
            if let Err(e) = &r
                && e.kind == ErrorKind::Refused
                && !to.is_main()
            {
                log::info!(
                    target: LOG,
                    "permission request: topic {} refused ({}), main chat instead",
                    to.native().1,
                    e.description
                );
            }
            r
        })
        .await
    }

    /// `_finish`: writes the outcome under the request (and removes the buttons). With `keep` the request stays in
    /// the table and nothing is logged.
    async fn finish(&self, pid: u64, outcome: &str, keep: bool) {
        let found = {
            let mut st = lock(&self.state);
            if keep {
                st.pending.get(&pid).map(|p| (p.text.clone(), p.message))
            } else {
                st.pending.remove(&pid).map(|p| (p.text, p.message))
            }
        };
        let Some((text, at)) = found else {
            return;
        };
        let text = format!("{text}\n\n{outcome}");
        if !keep {
            self.owner.record(&text).await;
        }
        if let Err(e) = self.owner.edit(&at, &text).await {
            log::info!(target: LOG, "could not update permission request #{pid}: {e}");
        }
    }

    // --- the owner's taps ----------------------------------------------------------------------------------------

    /// `handle_callback`: a tap on a `pm:{pid}:{nonce}:{y|n}` button. Always answers the tap (with a notice when
    /// there is one).
    ///
    /// # Errors
    /// [`PressFailed`] where Python's `handle_callback` raises: a nonce with a non-ASCII character reaches
    /// `secrets.compare_digest`, which raises `TypeError`. The tap is answered first, without a notice (the `finally`
    /// of the Python function), and nothing is resolved; the bridge's handler logs the failure
    /// (`[profile] message handler failed`, `assistant_bridge.bot`).
    pub async fn handle_press(&self, press: &ButtonPress) -> Result<(), PressFailed> {
        let (notice, failure) = match self.press_notice(press) {
            Ok(notice) => (notice, None),
            Err(failed) => (None, Some(failed)),
        };
        self.owner.answer_press(&press.id, notice).await;
        failure.map_or(Ok(()), Err)
    }

    fn press_notice(&self, press: &ButtonPress) -> Result<Option<&'static str>, PressFailed> {
        if !press.from_owner {
            log::warn!(
                target: LOG,
                "permission button pressed by a stranger (id={}); ignored",
                press.from_id.as_deref().unwrap_or("None")
            );
            return Ok(None);
        }
        let owner = self.owner.owner();
        let Some(on) = press.on.as_ref() else {
            return Ok(None);
        };
        if press.conv_kind != ConvKind::Direct || !self.owner.same_chat(&on.conv, &owner) {
            return Ok(None);
        }
        if press.edited {
            return Ok(Some("This request is closed."));
        }
        let ChoiceId(data) = &press.choice;
        // `_, raw_id, nonce, answer = data.split(":")` and `pid = int(raw_id)`: a `ValueError` is a silent return
        let Some(parts) = choice_id::split(data) else {
            return Ok(None);
        };
        let Some(key) = choice_id::python_int(parts.raw_id) else {
            return Ok(None);
        };
        let mut st = lock(&self.state);
        // `p is None or p.future.done() or p.message_id != ... or not secrets.compare_digest(p.nonce, nonce)`, in
        // that order: the `TypeError` of a non-ASCII nonce is only reached for a request that is open and is under
        // this message
        let open = match key {
            IntKey::Id(pid) => st
                .pending
                .get_mut(&pid)
                .filter(|p| p.tx.is_some() && p.message.id == on.id),
            IntKey::Other => None,
        };
        let Some(p) = open else {
            return Ok(Some("This request is closed."));
        };
        match choice_id::compare_digest(&p.nonce, parts.nonce) {
            None => return Err(PressFailed(NON_ASCII_NONCE)),
            Some(false) => return Ok(Some("This request is closed.")),
            Some(true) => {}
        }
        let approved = parts.answer == "y";
        if let Some(tx) = p.tx.take() {
            let _ = tx.send(Some(approved));
        }
        Ok(Some(if approved { "Allowed" } else { "Rejected" }))
    }
}

/// The text of the `TypeError` `secrets.compare_digest` raises for a non-ASCII `str`.
const NON_ASCII_NONCE: &str =
    "TypeError: comparing strings with non-ASCII characters is not supported";

/// A tap on which Python's `handle_callback` raised (see [`PermissionBroker::handle_press`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PressFailed(pub &'static str);

impl std::fmt::Display for PressFailed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for PressFailed {}

#[cfg(test)]
mod tests {
    use super::*;

    fn dict(json: &str) -> Dict {
        match pyjson::loads(json) {
            Ok(Value::Dict(ref d)) => d.clone(),
            other => panic!("not a dict: {other:?}"),
        }
    }

    #[test]
    fn package_names_follow_the_python_pattern() {
        for ok in ["vim", "a", "librsvg2-bin", "g++", "libc6.1", "0ad", "vim\n"] {
            assert!(valid_package(ok), "{ok:?}");
        }
        for bad in [
            "",
            "Vim",
            "-x",
            ".x",
            "a b",
            "a\n\n",
            "\n",
            "vim\r\n",
            "é",
            &"a".repeat(64),
            "a;b",
            "a_b",
        ] {
            assert!(!valid_package(bad), "{bad:?}");
        }
        assert!(valid_package(&"a".repeat(63)));
        assert!(valid_package(&format!("{}\n", "a".repeat(63))));
    }

    #[test]
    fn describe_bash() {
        let d = dict(r#"{"command": "ls -la", "description": "list"}"#);
        assert_eq!(
            describe("Bash", &d).ok().flatten().as_deref(),
            Some("Run a command:\n\nls -la\n\n(list)")
        );
        let d = dict(r#"{"command": "ls"}"#);
        assert_eq!(
            describe("Bash", &d).ok().flatten().as_deref(),
            Some("Run a command:\n\nls")
        );
        // A missing command is "", a null one is "None", a number its repr.
        assert_eq!(
            describe("Bash", &Dict::new()).ok().flatten().as_deref(),
            Some("Run a command:\n\n")
        );
        let d = dict(r#"{"command": null, "description": 5}"#);
        assert_eq!(
            describe("Bash", &d).ok().flatten().as_deref(),
            Some("Run a command:\n\nNone\n\n(5)")
        );
    }

    #[test]
    fn describe_hides_what_is_invisible_and_refuses_what_is_long() {
        let d = dict(r#"{"command": "echo \u202e\u0000 a\tb\nc"}"#);
        assert_eq!(
            describe("Bash", &d).ok().flatten().as_deref(),
            Some("Run a command:\n\necho \\u202e\\u0000 a\tb\nc")
        );
        let long = format!("{{\"command\": \"{}\"}}", "x".repeat(3001));
        assert_eq!(describe("Bash", &dict(&long)).ok(), Some(None));
        let exact = format!("{{\"command\": \"{}\"}}", "x".repeat(3000));
        assert!(describe("Bash", &dict(&exact)).ok().flatten().is_some());
        // The limit counts the characters after `visible` (a 6-character escape each).
        let hidden = format!("{{\"command\": \"{}\"}}", "\\u202e".repeat(501));
        assert_eq!(describe("Bash", &dict(&hidden)).ok(), Some(None));
    }

    #[test]
    fn describe_files_and_other_tools() {
        let d = dict(r#"{"file_path": "/w/a.txt", "content": "h\u00e9llo", "n": 1.0}"#);
        assert_eq!(
            describe("Write", &d).ok().flatten().as_deref(),
            Some("Write the file /w/a.txt:\n\n{\n \"content\": \"h\u{e9}llo\",\n \"n\": 1.0\n}")
        );
        let d = dict(r#"{"notebook_path": "/w/n.ipynb", "file_path": "", "x": [1, {"y": null}]}"#);
        assert_eq!(
            describe("NotebookEdit", &d).ok().flatten().as_deref(),
            Some(
                "NotebookEdit the file /w/n.ipynb:\n\n{\n \"x\": [\n  1,\n  {\n   \"y\": null\n  }\n ]\n}"
            )
        );
        assert_eq!(
            describe("Edit", &dict(r#"{"file_path": "/a"}"#))
                .ok()
                .flatten()
                .as_deref(),
            Some("Edit the file /a:\n\n{}")
        );
        let d = dict(r#"{"url": "https://x.y/", "b": true}"#);
        assert_eq!(
            describe("WebFetch", &d).ok().flatten().as_deref(),
            Some("Use WebFetch:\n\n{\n \"url\": \"https://x.y/\",\n \"b\": true\n}")
        );
        assert_eq!(
            describe("Gl\u{200b}ob", &Dict::new())
                .ok()
                .flatten()
                .as_deref(),
            Some("Use Gl\\u200bob:\n\n{}")
        );
        let long = format!("{{\"x\": \"{}\"}}", "y".repeat(3000));
        assert_eq!(describe("Foo", &dict(&long)).ok(), Some(None));
    }

    #[test]
    fn the_package_question() {
        let p = |v: &[&str]| v.iter().map(|s| (*s).to_owned()).collect::<Vec<_>>();
        assert_eq!(
            package_question(&p(&["vim"]), &p(&["vim"]), "to read a file"),
            "Install Ubuntu packages (apt):\n\nvim\n\nWhy: to read a file"
        );
        assert_eq!(
            package_question(&p(&["a", "b"]), &p(&["a", "x", "y"]), ""),
            "Install Ubuntu packages (apt):\n\na b\n\nThis also adds 2 other package(s): x y\n\nWhy: (no reason given)"
        );
        let many: Vec<String> = (0..45).map(|i| format!("p{i}")).collect();
        let q = package_question(&p(&["a"]), &many, "r\u{202e}");
        assert!(
            q.contains("This also adds 45 other package(s): p0 p1"),
            "{q}"
        );
        assert!(q.contains(" p39 \u{2026} (+5)\n\nWhy: r\\u202e"), "{q}");
        let long = "z".repeat(600);
        let q = package_question(&p(&["a"]), &p(&["a"]), &long);
        assert!(q.ends_with(&format!("Why: {}", "z".repeat(500))));
    }

    #[test]
    fn plan_new_is_iterated_like_python() {
        let n = |j: &str| new_packages(&dict(j));
        assert_eq!(n(r#"{}"#), Ok(vec![]));
        assert_eq!(
            n(r#"{"new": ["a", 1, "b"]}"#),
            Ok(vec!["a".into(), "b".into()])
        );
        assert_eq!(n(r#"{"new": "ab"}"#), Ok(vec!["a".into(), "b".into()]));
        assert_eq!(n(r#"{"new": {"k": 1}}"#), Ok(vec!["k".into()]));
        assert!(n(r#"{"new": null}"#).is_err());
        assert!(n(r#"{"new": 5}"#).is_err());
    }
}
