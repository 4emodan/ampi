//! The claude runner (Python `claude_runner.py`): one conversation turn through `claude -p`.
//!
//! Process rules (design 8.1 and S2, `docs/rust/stage2-bridge.md`):
//!
//! * No shell. `env_clear`, then the cleaned environment, the working directory, three pipes. `kill_on_drop` is off.
//! * `on_spawn` is awaited before the prompt is written, so that nothing the child does can come before its
//!   registration.
//! * One `select!` over the collection, the timeout and the cancel token. The child is owned outside it: the losing
//!   arms only borrow it. Every way out (finished, timeout, cancel, a refused registration, shutdown) goes through the
//!   one [`stop`]: SIGTERM, 10 s, SIGKILL, reap. `on_exit` is awaited after it, on every path. A future that holds
//!   the child is never dropped.
//! * The run is cancelled with a [`CancelToken`], never by dropping its future.
//!
//! Python's behaviour is kept exactly, quirks included: [`parse_output`] (a non-zero exit with subtype `success` and
//! an empty result reports `success`), `AMPI_ORIGIN` of the bridge's own environment is passed on when a run has no
//! origin, the timeout runs from after `on_spawn`, a timed-out run is not retried.
//!
//! Python's lone surrogate in a prompt (`UnicodeEncodeError` after the spawn, the child left running) cannot occur
//! here: a Rust `&str` holds none. The prompt is `&str`; whoever holds a `PyStr` with a surrogate must decide first.

use std::ffi::{OsStr, OsString};
use std::future::Future;
use std::io;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::ExitStatusExt;
use std::path::PathBuf;
use std::pin::Pin;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use pyjson::{DumpOptions, Value};
use pytext::pyre::{Flags, PyRegex};
use pytext::strs;
use tokio::sync::{Semaphore, watch};
use watch_spec::py;

use crate::registry::Tag;

const LOG: &str = "assistant_bridge.claude_runner";

/// Environment variables that would switch Claude Code from the subscription login to pay-per-use API billing.
pub const BILLING_ENV_VARS: [&str; 2] = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"];

/// `_MISSING_SESSION` (`re.I`).
pub const MISSING_SESSION_PATTERN: &str = "no conversation found";
/// `_SESSION_IN_USE` (`re.I`).
pub const SESSION_IN_USE_PATTERN: &str = "already in use";

/// The edit tools of `claude_runner._EDIT_TOOLS` (a set in Python; the order is the sorted one).
pub const EDIT_TOOLS_SCOPED: [&str; 4] = ["Edit", "MultiEdit", "NotebookEdit", "Write"];
/// File edits are limited to the working directory.
pub const WORKSPACE_EDIT: &str = "Edit(./**)";

/// Reads Claude must never make, and edits it must never make (`claude_runner.DENIED_TOOLS`; the order is the argv).
pub const DENIED_TOOLS: [&str; 18] = [
    "Read(//proc/**)",
    "Read(//etc/claude-assistant/**)",
    "Read(~/.config/**)",
    "Read(~/.claude/**)",
    "Read(~/.claude.json)",
    "Read(~/config.toml)",
    "Read(~/config.toml.*)",
    "Read(~/.ssh/**)",
    "Read(~/data/**)",
    "Edit(./.claude/**)",
    "Edit(./.mcp.json)",
    "Edit(./CLAUDE.md)",
    "Edit(./CLAUDE.local.md)",
    "Edit(./**/CLAUDE.md)",
    "Edit(./**/CLAUDE.local.md)",
    "Edit(./watchers/INDEX.md)",
    "Edit(./watchers/*/STATUS.md)",
    "mcp__ampi__approve",
];

/// Only the watcher builder writes watcher files.
pub const WATCHERS_DENY: &str = "Edit(./watchers/**)";

/// How long a child gets after SIGTERM before SIGKILL.
pub const STOP_TERM_WAIT: Duration = Duration::from_secs(10);

/// The text of a run the tools service would not register for a topic with limits of its own.
pub const NOT_REGISTERED_TEXT: &str = "the tools service isn't reachable, and this topic has limits of its own: nothing was run. Try again in a minute.";

/// A process environment, **in order** (a Python `dict`): `os.environ`'s order, then the keys that were added. Names
/// and values are bytes on Linux, so they are `OsString`. Setting a name that is there keeps its place, as a dict does.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Env(Vec<(OsString, OsString)>);

impl Env {
    /// No variables.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// `env[name] = value`: replaces the value in place, or appends.
    pub fn insert(&mut self, name: impl Into<OsString>, value: impl Into<OsString>) {
        let (name, value) = (name.into(), value.into());
        match self.0.iter_mut().find(|(k, _)| *k == name) {
            Some(slot) => slot.1 = value,
            None => self.0.push((name, value)),
        }
    }

    /// `env.get(name)`.
    #[must_use]
    pub fn get(&self, name: impl AsRef<OsStr>) -> Option<&OsString> {
        let name = name.as_ref();
        self.0.iter().find(|(k, _)| k == name).map(|(_, v)| v)
    }

    /// The variables, in order.
    pub fn iter(&self) -> impl Iterator<Item = (&OsString, &OsString)> {
        self.0.iter().map(|(k, v)| (k, v))
    }

    /// How many variables.
    #[must_use]
    pub fn len(&self) -> usize {
        self.0.len()
    }

    /// No variables at all.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
}

impl FromIterator<(OsString, OsString)> for Env {
    fn from_iter<T: IntoIterator<Item = (OsString, OsString)>>(iter: T) -> Self {
        let mut env = Self::new();
        for (k, v) in iter {
            env.insert(k, v);
        }
        env
    }
}

/// A boxed future (the traits below are used as trait objects).
pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// `clean_env`: a copy of the environment without bot tokens and API-billing credentials, in the order it came (a
/// Python dict comprehension over `os.environ`). Names are exact and case sensitive; everything else (`AMPI_ORIGIN`
/// included) passes.
pub fn clean_env<I, S>(environ: I, secret_names: &[S]) -> Env
where
    I: IntoIterator<Item = (OsString, OsString)>,
    S: AsRef<str>,
{
    environ
        .into_iter()
        .filter(|(k, _)| {
            let Some(k) = k.to_str() else {
                return true;
            };
            !(BILLING_ENV_VARS.contains(&k) || secret_names.iter().any(|s| s.as_ref() == k))
        })
        .collect()
}

/// `scope_tools`: an edit rule (base name Edit, Write, MultiEdit or NotebookEdit) that does not start with
/// `Edit(./` or `Write(./`, or that holds `..` anywhere, becomes `Edit(./**)`. Duplicates are dropped after the
/// rewrite, the first one wins.
#[must_use]
pub fn scope_tools<S: AsRef<str>>(allowed: &[S]) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for tool in allowed {
        let tool = tool.as_ref();
        let base = tool.split('(').next().unwrap_or("");
        let tool = if EDIT_TOOLS_SCOPED.contains(&base)
            && (!(tool.starts_with("Edit(./") || tool.starts_with("Write(./"))
                || tool.contains(".."))
        {
            WORKSPACE_EDIT
        } else {
            tool
        };
        if !out.iter().any(|t| t == tool) {
            out.push(tool.to_owned());
        }
    }
    out
}

/// The arguments of [`build_args`] (Python's keywords).
#[derive(Debug, Clone, Copy)]
pub struct BuildArgs<'a> {
    /// The claude command (`config.claude_command`).
    pub command: &'a [String],
    /// The session id.
    pub session_id: &'a str,
    /// `--resume` instead of `--session-id`.
    pub resume: bool,
    /// `--model`, when not empty.
    pub model: Option<&'a str>,
    /// `--allowedTools`, when not empty.
    pub allowed_tools: &'a [String],
    /// `--append-system-prompt`, when not empty.
    pub append_system_prompt: Option<&'a str>,
    /// Appended last.
    pub extra_args: &'a [String],
    /// `--settings`, when not empty.
    pub settings_file: Option<&'a str>,
    /// `--tools` (an empty string is passed: no built-in tools).
    pub tools: Option<&'a str>,
    /// `--system-prompt` (an empty string is passed).
    pub system_prompt: Option<&'a str>,
    /// `--json-schema`.
    pub json_schema: Option<&'a str>,
    /// Only the watcher builder: no watchers deny rule.
    pub watchers_edit: bool,
    /// Appended to the denied tools.
    pub extra_denied: &'a [String],
    /// `--setting-sources` (an empty string is passed).
    pub setting_sources: Option<&'a str>,
}

fn non_empty(s: Option<&str>) -> Option<&str> {
    s.filter(|s| !s.is_empty())
}

/// `build_args`: the whole argv.
#[must_use]
pub fn build_args(a: &BuildArgs<'_>) -> Vec<String> {
    let mut args: Vec<String> = a.command.to_vec();
    args.extend(
        ["-p", "--output-format", "json", "--strict-mcp-config"]
            .iter()
            .map(|s| (*s).to_owned()),
    );
    let mut flag = |name: &str, value: &str| {
        args.push(name.to_owned());
        args.push(value.to_owned());
    };
    if let Some(v) = a.tools {
        flag("--tools", v);
    }
    if let Some(v) = a.setting_sources {
        flag("--setting-sources", v);
    }
    if let Some(v) = a.system_prompt {
        flag("--system-prompt", v);
    }
    if let Some(v) = a.json_schema {
        flag("--json-schema", v);
    }
    if let Some(v) = non_empty(a.settings_file) {
        flag("--settings", v);
    }
    flag(
        if a.resume { "--resume" } else { "--session-id" },
        a.session_id,
    );
    if let Some(v) = non_empty(a.model) {
        flag("--model", v);
    }
    if !a.allowed_tools.is_empty() {
        flag("--allowedTools", &scope_tools(a.allowed_tools).join(","));
    }
    let mut denied: Vec<&str> = DENIED_TOOLS.to_vec();
    if !a.watchers_edit {
        denied.push(WATCHERS_DENY);
    }
    denied.extend(a.extra_denied.iter().map(String::as_str));
    flag("--disallowedTools", &denied.join(","));
    if let Some(v) = non_empty(a.append_system_prompt) {
        flag("--append-system-prompt", v);
    }
    args.extend(a.extra_args.iter().cloned());
    args
}

/// What `parse_output` finds, with the JSON values as claude sent them (Python carries a `result` that is not text
/// as it is; [`RunResult`] is the typed version).
#[derive(Debug, Clone, PartialEq)]
pub struct Parsed {
    /// Success.
    pub ok: bool,
    /// The text (a `str`, unless claude sent something else).
    pub text: Value,
    /// Why it failed.
    pub error: Option<String>,
    /// `total_cost_usd`, as sent (`None` when absent).
    pub cost_usd: Value,
    /// `duration_ms`, as sent.
    pub duration_ms: Value,
}

/// The last `n` code points (`s[-n:]`).
fn tail(s: &str, n: usize) -> &str {
    let count = s.chars().count();
    if count <= n {
        return s;
    }
    let skip = count - n;
    s.char_indices().nth(skip).map_or("", |(i, _)| &s[i..])
}

/// `parse_output`, with the values as they are in the JSON.
#[must_use]
pub fn parse_output_value(returncode: i32, stdout: &str, stderr: &str) -> Parsed {
    let mut found: Option<Value> = None;
    for line in strs::splitlines(strs::strip(stdout)).into_iter().rev() {
        let line = strs::strip(line);
        if line.starts_with('{')
            && let Ok(v) = pyjson::loads(line)
            && matches!(v, Value::Dict(_))
        {
            found = Some(v);
            break;
        }
    }
    let Some(Value::Dict(payload)) = &found else {
        let err = strs::strip(stderr);
        let out = strs::strip(stdout);
        let detail = if !err.is_empty() {
            err.to_owned()
        } else if !out.is_empty() {
            out.to_owned()
        } else {
            format!("exit code {returncode}")
        };
        return Parsed {
            ok: false,
            text: Value::str(""),
            error: Some(tail(&detail, 1500).to_owned()),
            cost_usd: Value::Null,
            duration_ms: Value::Null,
        };
    };

    let mut text = {
        let r = py::get(payload, "result");
        if py::truthy(r) {
            r.clone()
        } else {
            Value::str("")
        }
    };
    if !py::truthy(&text) {
        let so = py::get(payload, "structured_output");
        if matches!(so, Value::Dict(_) | Value::List(_))
            && let Ok(s) = pyjson::dumps_py(so, &DumpOptions::no_ascii())
        {
            text = Value::Str(s);
        }
    }
    let subtype = payload.get(&py::key("subtype"));
    let subtype_is_success =
        subtype.is_none_or(|v| matches!(v, Value::Str(s) if s.as_str() == Some("success")));
    let is_error = py::truthy(py::get(payload, "is_error")) || !subtype_is_success;
    let cost_usd = py::get(payload, "total_cost_usd").clone();
    let duration_ms = py::get(payload, "duration_ms").clone();
    if is_error || returncode != 0 {
        let stderr_tail = tail(strs::strip(stderr), 1500);
        let detail = if py::truthy(&text) {
            py::str_of(&text)
        } else if let Some(st) = subtype.filter(|v| py::truthy(v)) {
            py::str_of(st)
        } else if !stderr_tail.is_empty() {
            stderr_tail.to_owned()
        } else {
            format!("exit code {returncode}")
        };
        return Parsed {
            ok: false,
            text,
            error: Some(detail),
            cost_usd,
            duration_ms,
        };
    }
    Parsed {
        ok: true,
        text,
        error: None,
        cost_usd,
        duration_ms,
    }
}

/// The result of a run (Python's `RunResult`).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct RunResult {
    /// It worked.
    pub ok: bool,
    /// Claude's answer.
    pub text: String,
    /// Why it did not.
    pub error: Option<String>,
    /// `total_cost_usd` (a number; anything else is `None` here).
    pub cost_usd: Option<f64>,
    /// `duration_ms` (an integer; anything else is `None` here).
    pub duration_ms: Option<i64>,
    /// Stopped by the timeout.
    pub timed_out: bool,
    /// Stopped by the owner (`/cancel`); set by the caller, as in Python.
    pub cancelled: bool,
}

impl RunResult {
    fn failed(error: impl Into<String>) -> Self {
        Self {
            error: Some(error.into()),
            ..Self::default()
        }
    }
}

impl From<Parsed> for RunResult {
    /// A `result` that is not text becomes its `str()`; a cost or duration that is not a number is dropped. Neither
    /// is a shape claude sends (Python carries them as they are and would fail later).
    fn from(p: Parsed) -> Self {
        let cost_usd = match &p.cost_usd {
            Value::Float(f) => Some(*f),
            Value::Int(n) => n.to_f64(),
            _ => None,
        };
        let duration_ms = match &p.duration_ms {
            Value::Int(n) => n.to_i64(),
            _ => None,
        };
        Self {
            ok: p.ok,
            text: py::str_of(&p.text),
            error: p.error,
            cost_usd,
            duration_ms,
            timed_out: false,
            cancelled: false,
        }
    }
}

/// `parse_output`.
#[must_use]
pub fn parse_output(returncode: i32, stdout: &str, stderr: &str) -> RunResult {
    parse_output_value(returncode, stdout, stderr).into()
}

/// `(scope, restricted, limited)` of `topics.Info.run`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Topic {
    /// Sent to the tools service as `topic`.
    pub scope: String,
    /// The run may not go on without a registration.
    pub restricted: bool,
    /// The topic has limits of its own (for the control socket).
    pub limited: bool,
}

/// Why a hook failed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HookError {
    /// Python's `NotRegistered`: the run may not go on.
    NotRegistered,
    /// Any other error: logged, the run goes on.
    Failed(String),
}

/// `ClaudeRunner.on_spawn` and `on_exit`: told which process each run is and where it comes from.
pub trait RunHooks: Send + Sync {
    /// Awaited after the spawn and before the prompt is written. `origin` is `private` for a run with none.
    fn on_spawn<'a>(
        &'a self,
        pid: u32,
        origin: &'a str,
        tag: &'a Tag,
        topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>>;

    /// Awaited after the process is gone, on every path. A failure is ignored.
    fn on_exit(&self, pid: u32) -> BoxFuture<'_, Result<(), HookError>>;
}

/// What is run.
#[derive(Debug, Clone)]
pub struct SpawnSpec {
    /// Program and arguments (no shell).
    pub argv: Vec<String>,
    /// Working directory.
    pub cwd: PathBuf,
    /// The whole environment (nothing is inherited).
    pub env: Env,
}

/// How a child ended.
#[derive(Debug, Clone)]
pub struct Exit {
    /// Python's `returncode`: the exit code, or minus the signal.
    pub code: i32,
    /// What it wrote to stdout.
    pub stdout: Vec<u8>,
    /// What it wrote to stderr.
    pub stderr: Vec<u8>,
}

/// The child process, as the runner needs it. The real one is [`TokioProcess`]; tests use a fake.
pub trait Process: Send {
    /// The process id.
    fn pid(&self) -> u32;
    /// Writes `input` to stdin and closes it, reads stdout and stderr to the end, reaps the process
    /// (`Process.communicate`). Dropping the future is safe: the process is untouched and (as in Python, where the pipe
    /// transports outlive a cancelled `communicate`) its pipes stay open and are read on until the process is reaped or
    /// dropped; stdin stays open too, unless the prompt had been written and closed already.
    fn communicate<'a>(&'a mut self, input: &'a [u8]) -> BoxFuture<'a, io::Result<Exit>>;
    /// `returncode` if the process has been reaped (this reaps it if it has ended).
    fn try_wait(&mut self) -> io::Result<Option<i32>>;
    /// SIGTERM. `Ok(false)` when there is no such process (`ProcessLookupError`).
    fn terminate(&mut self) -> io::Result<bool>;
    /// SIGKILL.
    fn kill(&mut self);
    /// Waits for the process to end (and reaps it).
    fn wait(&mut self) -> BoxFuture<'_, ()>;
}

/// Starts processes.
pub trait Spawner: Send + Sync {
    /// Starts the process with three pipes.
    ///
    /// # Errors
    /// The `OSError` of the spawn (`FileNotFoundError` and so on).
    fn spawn(&self, spec: &SpawnSpec) -> io::Result<Box<dyn Process>>;
}

/// Python's `returncode` of an exit status.
fn returncode(status: std::process::ExitStatus) -> i32 {
    status
        .code()
        .unwrap_or_else(|| -status.signal().unwrap_or(0))
}

/// `tokio::process`, with no shell and no `kill_on_drop`.
#[derive(Debug, Clone, Copy, Default)]
pub struct TokioSpawner;

/// Where `env(1)` is (see [`TokioSpawner`]).
const ENV_BINARY: &str = "/usr/bin/env";

impl Spawner for TokioSpawner {
    fn spawn(&self, spec: &SpawnSpec) -> io::Result<Box<dyn Process>> {
        let Some((program, rest)) = spec.argv.split_first() else {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "empty command"));
        };
        let mut cmd = if spec.env.is_sorted() || program.contains('=') {
            let mut cmd = tokio::process::Command::new(program);
            cmd.env_clear().args(rest).envs(spec.env.iter());
            cmd
        } else {
            // `std::process::Command` keeps the environment in a sorted map, so the order a Python `dict` has would
            // be lost. `env -i -- NAME=VALUE... program args...` puts the variables in the child's `environ` in the
            // order given, and execs the program under the same name (argv[0], and the PATH search in the new
            // environment, are Python's). A program that cannot be started is reported here, as the `OSError` Python
            // raises: `env` itself would only exit with 126 or 127.
            check_program(program, &spec.env, &spec.cwd)?;
            let mut cmd = tokio::process::Command::new(ENV_BINARY);
            cmd.env_clear().arg("-i").arg("--");
            for (k, v) in spec.env.iter() {
                let mut assignment = k.clone().into_vec();
                assignment.push(b'=');
                assignment.extend_from_slice(v.as_bytes());
                cmd.arg(OsString::from_vec(assignment));
            }
            cmd.arg(program).args(rest);
            cmd
        };
        let mut child = cmd
            .current_dir(&spec.cwd)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(false)
            .spawn()?;
        let pid = child
            .id()
            .ok_or_else(|| io::Error::other("the process ended before it had a pid"))?;
        let pipes = start_pipes(&mut child);
        Ok(Box::new(TokioProcess {
            child,
            pid,
            pipes: Some(pipes),
        }))
    }
}

impl Env {
    /// Whether the order is the one `std::process::Command` sends anyway (its environment is a sorted map).
    fn is_sorted(&self) -> bool {
        self.0.windows(2).all(|w| w[0].0 < w[1].0)
    }
}

/// What Python's `_posixsubprocess` would find when it runs `program` (a name searched in the new environment's
/// `PATH`, or a path relative to the new working directory): `Ok` if something executable is there, else the `OSError`
/// it raises (`FileNotFoundError`, or `PermissionError` for a file that is not executable).
fn check_program(program: &str, env: &Env, cwd: &std::path::Path) -> io::Result<()> {
    let try_path = |p: &std::path::Path| -> io::Result<()> {
        let m = std::fs::metadata(p)?;
        if m.is_file() && m.permissions().mode() & 0o111 != 0 {
            Ok(())
        } else {
            Err(io::Error::from_raw_os_error(13))
        }
    };
    if program.contains('/') {
        return try_path(&cwd.join(program));
    }
    let path = env
        .get("PATH")
        .map_or_else(|| OsString::from("/bin:/usr/bin"), Clone::clone);
    let mut denied = None;
    for dir in path.as_bytes().split(|b| *b == b':') {
        let dir = std::path::Path::new(OsStr::from_bytes(dir));
        match try_path(&cwd.join(dir).join(program)) {
            Ok(()) => return Ok(()),
            Err(e) if e.raw_os_error() == Some(13) => denied = Some(e),
            Err(_) => {}
        }
    }
    Err(denied.unwrap_or_else(|| io::Error::from_raw_os_error(2)))
}

/// The three pipes of a running child. stdout and stderr are read from the moment of the spawn, each by a task of its
/// own (Python's stream readers are attached by `create_subprocess_exec`); stdin is written by a task that the first
/// [`TokioProcess::communicate`] starts. They outlive that future: Python's `communicate` is cancelled by the timeout or
/// the cancel, but the pipe *transports* stay open and the child keeps writing into them while it handles SIGTERM (what
/// it writes is read and thrown away). The tasks end when the pipes reach end of file, or when the process is reaped
/// or dropped.
struct Pipes {
    /// Not written yet (until `communicate`).
    stdin: Option<tokio::process::ChildStdin>,
    writer: Option<tokio::task::JoinHandle<io::Result<()>>>,
    stdout: tokio::task::JoinHandle<io::Result<Vec<u8>>>,
    stderr: tokio::task::JoinHandle<io::Result<Vec<u8>>>,
    /// Set when the `communicate` future was dropped before it was done.
    abandoned: Arc<AtomicBool>,
}

impl Pipes {
    fn abort(&self) {
        if let Some(w) = &self.writer {
            w.abort();
        }
        self.stdout.abort();
        self.stderr.abort();
    }
}

impl std::fmt::Debug for Pipes {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Pipes")
    }
}

/// A child of [`TokioSpawner`].
#[derive(Debug)]
pub struct TokioProcess {
    child: tokio::process::Child,
    pid: u32,
    pipes: Option<Pipes>,
}

/// Marks the pipes as abandoned when the `communicate` future is dropped before it is done.
struct AbandonGuard(Option<Arc<AtomicBool>>);

impl Drop for AbandonGuard {
    fn drop(&mut self) {
        if let Some(flag) = &self.0 {
            flag.store(true, Ordering::SeqCst);
        }
    }
}

/// A child that stops reading early is not an error (`communicate` ignores both).
fn ignorable(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::BrokenPipe | io::ErrorKind::ConnectionReset
    )
}

/// Starts the readers of stdout and stderr; keeps stdin for [`write_stdin`].
fn start_pipes(child: &mut tokio::process::Child) -> Pipes {
    use tokio::io::AsyncReadExt;
    let (stdin, stdout, stderr) = (child.stdin.take(), child.stdout.take(), child.stderr.take());
    let stdout = tokio::spawn(async move {
        let mut buf = Vec::new();
        if let Some(mut p) = stdout {
            p.read_to_end(&mut buf).await?;
        }
        Ok(buf)
    });
    let stderr = tokio::spawn(async move {
        let mut buf = Vec::new();
        if let Some(mut p) = stderr {
            p.read_to_end(&mut buf).await?;
        }
        Ok(buf)
    });
    Pipes {
        stdin,
        writer: None,
        stdout,
        stderr,
        abandoned: Arc::new(AtomicBool::new(false)),
    }
}

/// Writes the prompt and closes stdin (`_feed_stdin`).
fn write_stdin(
    stdin: Option<tokio::process::ChildStdin>,
    input: Vec<u8>,
    abandoned: Arc<AtomicBool>,
) -> tokio::task::JoinHandle<io::Result<()>> {
    use tokio::io::AsyncWriteExt;
    tokio::spawn(async move {
        let Some(mut stdin) = stdin else {
            return Ok(());
        };
        if let Err(e) = stdin.write_all(&input).await
            && !ignorable(&e)
        {
            return Err(e);
        }
        if abandoned.load(Ordering::SeqCst) {
            // `communicate` was cancelled while it was still writing: Python never gets to `close()`, the pipe stays
            // open (this task is aborted when the child is reaped).
            std::future::pending::<()>().await;
        }
        drop(stdin);
        Ok(())
    })
}

fn joined<T>(r: Result<io::Result<T>, tokio::task::JoinError>) -> io::Result<T> {
    r.unwrap_or_else(|e| Err(io::Error::other(e)))
}

impl Process for TokioProcess {
    fn pid(&self) -> u32 {
        self.pid
    }

    fn communicate<'a>(&'a mut self, input: &'a [u8]) -> BoxFuture<'a, io::Result<Exit>> {
        Box::pin(async move {
            let Self { child, pipes, .. } = self;
            let Some(p) = pipes.as_mut() else {
                return Err(io::Error::other("no pipes"));
            };
            if p.writer.is_none() {
                p.writer = Some(write_stdin(
                    p.stdin.take(),
                    input.to_vec(),
                    Arc::clone(&p.abandoned),
                ));
            }
            let Some(writer) = p.writer.as_mut() else {
                return Err(io::Error::other("no writer"));
            };
            let mut guard = AbandonGuard(Some(Arc::clone(&p.abandoned)));
            let (w, o, e) = tokio::join!(writer, &mut p.stdout, &mut p.stderr);
            guard.0 = None;
            *pipes = None;
            joined(w)?;
            let (stdout, stderr) = (joined(o)?, joined(e)?);
            let status = child.wait().await?;
            Ok(Exit {
                code: returncode(status),
                stdout,
                stderr,
            })
        })
    }

    fn try_wait(&mut self) -> io::Result<Option<i32>> {
        let r = self.child.try_wait()?.map(returncode);
        if r.is_some()
            && let Some(p) = self.pipes.take()
        {
            p.abort();
        }
        Ok(r)
    }

    fn terminate(&mut self) -> io::Result<bool> {
        let Some(pid) = i32::try_from(self.pid)
            .ok()
            .and_then(rustix::process::Pid::from_raw)
        else {
            return Ok(false);
        };
        match rustix::process::kill_process(pid, rustix::process::Signal::TERM) {
            Ok(()) => Ok(true),
            Err(rustix::io::Errno::SRCH) => Ok(false),
            Err(e) => Err(e.into()),
        }
    }

    fn kill(&mut self) {
        // SIGKILL; an error means the process is gone.
        let _ = self.child.start_kill();
    }

    fn wait(&mut self) -> BoxFuture<'_, ()> {
        Box::pin(async move {
            let _ = self.child.wait().await;
            // Reaped: what is left in the pipes is of no use.
            if let Some(p) = self.pipes.take() {
                p.abort();
            }
        })
    }
}

impl Drop for TokioProcess {
    fn drop(&mut self) {
        if let Some(p) = self.pipes.take() {
            p.abort();
        }
    }
}

/// `_stop`: SIGTERM, up to [`STOP_TERM_WAIT`] for the process to leave, then SIGKILL and reap. A process that is
/// already gone is left alone. This is the only way a child is ended.
pub async fn stop(proc: &mut dyn Process) {
    stop_after(proc, STOP_TERM_WAIT).await;
}

/// [`stop`] with the patience given.
pub async fn stop_after(proc: &mut dyn Process, patience: Duration) {
    if matches!(proc.try_wait(), Ok(Some(_))) {
        return;
    }
    match proc.terminate() {
        Ok(true) => {}
        Ok(false) => return,
        Err(e) => log::warn!(target: LOG, "SIGTERM to {} failed: {e}", proc.pid()),
    }
    if tokio::time::timeout(patience, proc.wait()).await.is_err() {
        proc.kill();
        proc.wait().await;
    }
}

/// How a run is told to stop (`/cancel`, shutdown). Level-triggered: a token cancelled before the run reaches a
/// wait still stops it. Clones share the state.
#[derive(Debug, Clone)]
pub struct CancelToken {
    tx: Arc<watch::Sender<bool>>,
    rx: watch::Receiver<bool>,
}

impl Default for CancelToken {
    fn default() -> Self {
        Self::new()
    }
}

impl CancelToken {
    /// A token that is not cancelled.
    #[must_use]
    pub fn new() -> Self {
        let (tx, rx) = watch::channel(false);
        Self {
            tx: Arc::new(tx),
            rx,
        }
    }

    /// Cancels (once is enough; more calls do nothing).
    pub fn cancel(&self) {
        self.tx.send_replace(true);
    }

    /// Whether it was cancelled.
    #[must_use]
    pub fn is_cancelled(&self) -> bool {
        *self.rx.borrow()
    }

    /// Resolves when it is cancelled.
    pub async fn cancelled(&self) {
        let mut rx = self.rx.clone();
        loop {
            if *rx.borrow_and_update() {
                return;
            }
            if rx.changed().await.is_err() {
                // the sender lives in `self`: unreachable, but never spin
                std::future::pending::<()>().await;
            }
        }
    }
}

/// Why `run_turn` gave no result. (Python: `CancelledError`, `OSError`.)
#[derive(Debug)]
pub enum RunError {
    /// The run was cancelled; the child (if any) was stopped and `on_exit` has run.
    Cancelled,
    /// The spawn failed (`FileNotFoundError`, ...): nothing else ran, `on_exit` was not called.
    Spawn(io::Error),
    /// Reading the child's output failed (Python lets the `OSError` out and leaves the child; the Rust runner stops it
    /// first).
    Io(io::Error),
}

impl std::fmt::Display for RunError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Cancelled => f.write_str("cancelled"),
            Self::Spawn(e) | Self::Io(e) => write!(f, "{e}"),
        }
    }
}

impl std::error::Error for RunError {}

/// One turn (the keywords of `run_turn`).
#[derive(Debug, Clone, Default)]
pub struct Turn {
    /// Written to claude's stdin.
    pub prompt: String,
    /// Working directory.
    pub cwd: PathBuf,
    /// The conversation's session id.
    pub session_id: String,
    /// The session exists (`--resume`).
    pub started: bool,
    /// `--model`.
    pub model: Option<String>,
    /// `--allowedTools`.
    pub allowed_tools: Vec<String>,
    /// `--append-system-prompt`.
    pub append_system_prompt: Option<String>,
    /// Appended to the argv.
    pub extra_args: Vec<String>,
    /// `AMPI_ORIGIN`, e.g. `group:clip`; marks runs that handle outside content.
    pub origin: Option<String>,
    /// Merged over the runner's environment (before `AMPI_ORIGIN`), in this order: a name that is there keeps its place,
    /// a new one goes last (`{**self._env, **extra_env}`).
    pub extra_env: Vec<(String, String)>,
    /// What the run is for.
    pub tag: Tag,
    /// `--tools`.
    pub tools: Option<String>,
    /// `--system-prompt`.
    pub system_prompt: Option<String>,
    /// `--json-schema`.
    pub json_schema: Option<String>,
    /// Take a place in the runner's semaphore (Python's `semaphore=True`).
    pub semaphore: bool,
    /// The watcher builder.
    pub watchers_edit: bool,
    /// `--disallowedTools` additions.
    pub extra_denied: Vec<String>,
    /// `--setting-sources`.
    pub setting_sources: Option<String>,
    /// `topics.Info.run`.
    pub topic: Option<Topic>,
}

impl Turn {
    /// A turn with the semaphore on (Python's default) and everything else empty.
    #[must_use]
    pub fn new(prompt: &str, cwd: impl Into<PathBuf>, session_id: &str) -> Self {
        Self {
            prompt: prompt.to_owned(),
            cwd: cwd.into(),
            session_id: session_id.to_owned(),
            semaphore: true,
            ..Self::default()
        }
    }
}

fn session_regexes() -> Option<(&'static PyRegex, &'static PyRegex)> {
    static RE: OnceLock<Option<(PyRegex, PyRegex)>> = OnceLock::new();
    RE.get_or_init(|| {
        Some((
            PyRegex::new(MISSING_SESSION_PATTERN, Flags::I).ok()?,
            PyRegex::new(SESSION_IN_USE_PATTERN, Flags::I).ok()?,
        ))
    })
    .as_ref()
    .map(|(a, b)| (a, b))
}

fn found(re: &PyRegex, text: &str) -> bool {
    matches!(re.search(text), Ok(Some(_)))
}

/// How one attempt ended.
enum Ended {
    Done(io::Result<Exit>),
    TimedOut,
    Cancelled,
    NotRegistered,
}

/// `ClaudeRunner`.
pub struct Runner {
    command: Vec<String>,
    timeout_seconds: f64,
    sem: Semaphore,
    env: Env,
    settings_file: Option<String>,
    hooks: Option<Arc<dyn RunHooks>>,
    spawner: Arc<dyn Spawner>,
}

impl std::fmt::Debug for Runner {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Runner")
            .field("command", &self.command)
            .field("timeout_seconds", &self.timeout_seconds)
            .finish_non_exhaustive()
    }
}

impl Runner {
    /// `ClaudeRunner(command, timeout_seconds=, max_concurrent=, env=, settings_file=)`; `env` of `None` is the
    /// bridge's own environment without the billing variables.
    #[must_use]
    pub fn new(
        command: &[String],
        timeout_seconds: f64,
        max_concurrent: usize,
        env: Option<Env>,
        settings_file: Option<&str>,
    ) -> Self {
        let env = env.unwrap_or_else(|| clean_env(std::env::vars_os(), &[] as &[&str]));
        Self {
            command: command.to_vec(),
            timeout_seconds,
            sem: Semaphore::new(max_concurrent.min(Semaphore::MAX_PERMITS)),
            env,
            settings_file: settings_file.map(str::to_owned),
            hooks: None,
            spawner: Arc::new(TokioSpawner),
        }
    }

    /// Sets `on_spawn` and `on_exit`.
    #[must_use]
    pub fn with_hooks(mut self, hooks: Arc<dyn RunHooks>) -> Self {
        self.hooks = Some(hooks);
        self
    }

    /// Replaces the process starter (tests).
    #[must_use]
    pub fn with_spawner(mut self, spawner: Arc<dyn Spawner>) -> Self {
        self.spawner = spawner;
        self
    }

    /// The timeout, capped at 100 years: Python accepts any int, and `Instant + Duration` panics on overflow.
    fn timeout(&self) -> Duration {
        const CAP: Duration = Duration::from_secs(100 * 365 * 24 * 3600);
        Duration::try_from_secs_f64(self.timeout_seconds).map_or(CAP, |d| d.min(CAP))
    }

    async fn drive(&self, proc: &mut dyn Process, turn: &Turn, cancel: &CancelToken) -> Ended {
        if let Some(hooks) = &self.hooks {
            // Before claude reads its prompt (stdin), so no tool call can come before the registration.
            let origin = turn
                .origin
                .as_deref()
                .filter(|o| !o.is_empty())
                .unwrap_or("private");
            let pid = proc.pid();
            let hook = hooks.on_spawn(pid, origin, &turn.tag, turn.topic.as_ref());
            tokio::select! {
                biased;
                r = hook => match r {
                    Ok(()) => {}
                    Err(HookError::NotRegistered) => return Ended::NotRegistered,
                    Err(HookError::Failed(e)) => {
                        log::warn!(target: LOG, "could not register run {pid} with the tools service\n{e}");
                    }
                },
                () = cancel.cancelled() => return Ended::Cancelled,
            }
        }
        let comm = tokio::time::timeout(self.timeout(), proc.communicate(turn.prompt.as_bytes()));
        tokio::select! {
            biased;
            r = comm => match r {
                Ok(r) => Ended::Done(r),
                Err(_) => Ended::TimedOut,
            },
            () = cancel.cancelled() => Ended::Cancelled,
        }
    }

    async fn exec(
        &self,
        args: Vec<String>,
        turn: &Turn,
        cancel: &CancelToken,
    ) -> Result<RunResult, RunError> {
        if cancel.is_cancelled() {
            // told to stop before there is anything to stop
            return Err(RunError::Cancelled);
        }
        let mut env = self.env.clone();
        for (k, v) in &turn.extra_env {
            env.insert(k, v);
        }
        if let Some(origin) = turn.origin.as_deref().filter(|o| !o.is_empty()) {
            // Tells the tool commands (and so the owner's approval requests) that this run handles outside
            // content. Claude can't drop it: the allowed `Bash(tool:*)` rules don't match `env`/`unset` prefixes.
            // (Already set: it keeps its place and takes the new value, as in a dict.)
            env.insert("AMPI_ORIGIN", origin);
        }
        let spec = SpawnSpec {
            argv: args,
            cwd: turn.cwd.clone(),
            env,
        };
        let mut proc = self.spawner.spawn(&spec).map_err(RunError::Spawn)?;
        let pid = proc.pid();
        let ended = self.drive(&mut *proc, turn, cancel).await;
        // Every way out but a finished child ends it the one way. (The collection future is gone by now: it only
        // borrowed the child.)
        if !matches!(&ended, Ended::Done(Ok(_))) {
            stop(&mut *proc).await;
        }
        if let Some(hooks) = &self.hooks {
            let _ = hooks.on_exit(pid).await;
        }
        match ended {
            Ended::Done(Ok(exit)) => Ok(parse_output(
                exit.code,
                &String::from_utf8_lossy(&exit.stdout),
                &String::from_utf8_lossy(&exit.stderr),
            )),
            Ended::Done(Err(e)) => Err(RunError::Io(e)),
            Ended::TimedOut => Ok(RunResult {
                timed_out: true,
                ..RunResult::failed(format!("stopped after {} s", self.timeout_seconds as i64))
            }),
            Ended::Cancelled => Err(RunError::Cancelled),
            Ended::NotRegistered => Ok(RunResult::failed(NOT_REGISTERED_TEXT)),
        }
    }

    /// `run_turn`: sends one message to the conversation's Claude session. A new conversation creates the session
    /// with `--session-id`; later turns use `--resume`. If the stored state disagrees with Claude Code's (session
    /// missing or already created) it retries once the other way, keeping the session id.
    ///
    /// # Errors
    /// [`RunError::Cancelled`] after `cancel` fired (the child has been stopped, `on_exit` has run);
    /// [`RunError::Spawn`] if claude could not be started.
    pub async fn run_turn(&self, turn: &Turn, cancel: &CancelToken) -> Result<RunResult, RunError> {
        let _permit = if turn.semaphore {
            tokio::select! {
                biased;
                p = self.sem.acquire() => p.ok(),
                () = cancel.cancelled() => return Err(RunError::Cancelled),
            }
        } else {
            None
        };
        let mut resume = turn.started;
        let mut result = RunResult::failed("not run");
        for attempt in 0..2 {
            let args = build_args(&BuildArgs {
                command: &self.command,
                session_id: &turn.session_id,
                resume,
                model: turn.model.as_deref(),
                allowed_tools: &turn.allowed_tools,
                append_system_prompt: turn.append_system_prompt.as_deref(),
                extra_args: &turn.extra_args,
                settings_file: self.settings_file.as_deref(),
                tools: turn.tools.as_deref(),
                system_prompt: turn.system_prompt.as_deref(),
                json_schema: turn.json_schema.as_deref(),
                watchers_edit: turn.watchers_edit,
                extra_denied: &turn.extra_denied,
                setting_sources: turn.setting_sources.as_deref(),
            });
            result = self.exec(args, turn, cancel).await?;
            let error = result.error.as_deref().unwrap_or("");
            if result.ok || attempt == 1 || error.is_empty() {
                break;
            }
            let Some((missing, in_use)) = session_regexes() else {
                break;
            };
            if resume && found(missing, error) {
                log::warn!(target: LOG, "session {} not found by Claude Code, starting it fresh", turn.session_id);
                resume = false;
            } else if !resume && found(in_use, error) {
                log::warn!(target: LOG, "session {} already exists, resuming it", turn.session_id);
                resume = true;
            } else {
                break;
            }
        }
        Ok(result)
    }
}
