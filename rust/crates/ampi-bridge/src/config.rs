//! Loading and validating `config.toml`: `src/assistant_bridge/config.py`, function for function.
//!
//! Same keys, same defaults, same checks in the same order, same error texts. A `ConfigError` is Python's
//! `ConfigError` (exit status 2, the text on stderr, nothing on stdout); a [`Crash`] is any other exception that
//! `load_config` lets out (a file that is not UTF-8, a path of the wrong type, ...): Python then dies with a
//! traceback and exit status 1.
//!
//! The TOML is read by [`pytoml`] (a port of `tomllib`), never by the `toml` crate. Unknown keys are ignored.
//!
//! Python quirks reproduced on purpose (pinned in `tests/vectors/config_cases.json`):
//!
//! * `re.match(...)` with a `$` accepts a trailing newline, so a profile, group or watcher name of `"main\n"` is valid
//!   (design S5 / Q11);
//! * an absolute path from the config is not resolved (symlinks stay), a relative one is;
//! * `telegram_api` may have an empty query or fragment (`https://host?`), and its checks are those of `urlsplit`;
//! * `days` are cut to three letters after `lower()`, so `"Monday"` and `"MONTAG"` are `mon`;
//! * `owner_ids`, `chat_id` and the count limits accept integers of any size, which the Rust types cannot hold:
//!   integers beyond 64 bits in `owner_ids` and `chat_id` are refused with the text of an invalid value, and the
//!   limits saturate at `u64::MAX`.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use pytext::pyre::{Flags, PyRegex};
use pytext::strs;
use pytoml::{Table, Value};

use crate::pathlib::{self, Crash, Host};
use crate::urlcheck::{self, UrlVerdict};
use crate::zone;

/// `DEFAULT_ALLOWED_TOOLS`.
pub const DEFAULT_ALLOWED_TOOLS: [&str; 7] = [
    "Read",
    "Glob",
    "Grep",
    "Edit",
    "Write",
    "WebSearch",
    "WebFetch",
];

/// `WATCHER_KINDS`.
pub const WATCHER_KINDS: [&str; 7] = [
    "gmail",
    "todoist",
    "telegram",
    "youtube",
    "threads",
    "instagram",
    "schedule",
];

/// `DAYS`.
pub const DAYS: [&str; 7] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

/// Flags that would bypass the subscription login or the permission rules the bridge sets (`FORBIDDEN_FLAGS`).
pub const FORBIDDEN_FLAGS: [&str; 15] = [
    "--bare",
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--permission-mode",
    "--add-dir",
    "--settings",
    "--setting-sources",
    "--mcp-config",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--plugin-dir",
    "--permission-prompt-tool",
    "--permission-prompts",
];

/// The default `telegram_api`.
pub const DEFAULT_TELEGRAM_API: &str = "https://api.telegram.org";

/// Why a config did not load.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfigError {
    /// Python's `ConfigError(message)`: exit status 2.
    Invalid(String),
    /// Any other exception: Python's traceback and exit status 1.
    Crash(Crash),
}

impl std::fmt::Display for ConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Invalid(m) => f.write_str(m),
            Self::Crash(c) => write!(f, "{c}"),
        }
    }
}

impl std::error::Error for ConfigError {}

impl From<Crash> for ConfigError {
    fn from(c: Crash) -> Self {
        Self::Crash(c)
    }
}

fn invalid<T>(message: impl Into<String>) -> Result<T, ConfigError> {
    Err(ConfigError::Invalid(message.into()))
}

/// A Telegram group the bot acts in.
#[derive(Debug, Clone, PartialEq)]
pub struct Group {
    /// The group's (negative) chat id.
    pub chat_id: i64,
    /// Instructions live in `<workspace>/groups/<name>.md`.
    pub name: String,
    /// Messages arriving within this window are handled in one run.
    pub batch_seconds: f64,
    /// A new Claude session per batch, or one ongoing session.
    pub fresh_session: bool,
}

impl Group {
    /// `Group.instructions_path`.
    #[must_use]
    pub fn instructions_path(&self, workspace: &Path) -> PathBuf {
        workspace.join("groups").join(format!("{}.md", self.name))
    }
}

/// Something the bridge checks on its own (`Watcher`).
#[derive(Debug, Clone, PartialEq)]
pub struct Watcher {
    /// Instructions live in `<workspace>/watchers/<name>.md`.
    pub name: String,
    /// One of [`WATCHER_KINDS`].
    pub kind: String,
    /// Gmail search, Todoist filter, Telegram chat or YouTube channels (stripped).
    pub query: String,
    /// How often to check (not for a schedule).
    pub every_minutes: f64,
    /// Schedule: local times `HH:MM`.
    pub at: Vec<String>,
    /// Schedule: weekdays (three letters).
    pub days: Vec<String>,
    /// Tools for this watcher's runs; `None` is the profile's.
    pub allowed_tools: Option<Vec<String>>,
}

impl Watcher {
    /// `Watcher.instructions_path`.
    #[must_use]
    pub fn instructions_path(&self, workspace: &Path) -> PathBuf {
        workspace.join("watchers").join(format!("{}.md", self.name))
    }
}

/// Sockets of the optional helper services (`Tools`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tools {
    /// The tools daemon's socket.
    pub socket: String,
    /// The Telegram reader's socket.
    pub tg_reader_socket: String,
    /// Relay approval requests from ampi-tools to the owner.
    pub approvals: bool,
    /// The package installer's socket; empty is none.
    pub pkg_socket: String,
}

impl Default for Tools {
    fn default() -> Self {
        Self {
            socket: "/run/ampi-tools/tools.sock".to_owned(),
            tg_reader_socket: "/run/tg-reader/tg-reader.sock".to_owned(),
            approvals: false,
            pkg_socket: "/run/ampi-pkg/pkg.sock".to_owned(),
        }
    }
}

/// One bot (`Profile`).
#[derive(Debug, Clone, PartialEq)]
pub struct Profile {
    /// Lowercase letters, digits, `-` and `_` (and, as in Python, possibly one trailing newline).
    pub name: String,
    /// The environment variable that holds the bot token.
    pub bot_token_env: String,
    /// The token (read from the environment, stripped). Never printed, never passed in argv.
    pub bot_token: String,
    /// The owner's Telegram user ids, sorted and unique.
    pub owner_ids: Vec<i64>,
    /// The workspace directory.
    pub workspace: PathBuf,
    /// The model, if the profile sets one.
    pub model: Option<String>,
    /// Tools a run may use.
    pub allowed_tools: Vec<String>,
    /// Extra arguments for `claude`.
    pub extra_args: Vec<String>,
    /// Groups.
    pub groups: Vec<Group>,
    /// Watchers.
    pub watchers: Vec<Watcher>,
    /// A time zone name that [`zone::zone`] accepts.
    pub timezone: String,
    /// Ask the owner in Telegram when Claude wants something its rules do not allow.
    pub ask_permissions: bool,
}

impl Profile {
    /// The owner's private chat with the bot: `min(owner_ids)`.
    #[must_use]
    pub fn owner_chat_id(&self) -> i64 {
        self.owner_ids.iter().copied().min().unwrap_or(0)
    }

    /// `Profile.group`.
    #[must_use]
    pub fn group(&self, chat_id: i64) -> Option<&Group> {
        self.groups.iter().find(|g| g.chat_id == chat_id)
    }
}

/// The whole config (`Config`).
#[derive(Debug, Clone, PartialEq)]
pub struct Config {
    /// The command that starts claude (`claude_command`).
    pub claude_command: Vec<String>,
    /// The SQLite file.
    pub db_path: PathBuf,
    /// `max_concurrent_runs` (at least 1).
    pub max_concurrent_runs: u64,
    /// `run_timeout_seconds` (at least 1).
    pub run_timeout_seconds: u64,
    /// The profiles (at least one).
    pub profiles: Vec<Profile>,
    /// The helper services.
    pub tools: Tools,
    /// Root-owned Claude Code settings passed to every run.
    pub claude_settings: Option<PathBuf>,
    /// Where the Bot API lives (https only).
    pub telegram_api: String,
}

/// What `load_config` reads from its surroundings: the variables the bot tokens come from, and what `pathlib` reads
/// from the process.
#[derive(Debug, Clone)]
pub struct LoadEnv {
    /// `environ`: where the bot tokens are looked up.
    pub vars: HashMap<String, String>,
    /// `HOME`, the working directory and the password file.
    pub host: Host,
}

impl LoadEnv {
    /// This process.
    ///
    /// # Errors
    /// The working directory is gone.
    pub fn process() -> Result<Self, Crash> {
        Ok(Self {
            vars: std::env::vars_os()
                .map(|(k, v)| {
                    (
                        k.to_string_lossy().into_owned(),
                        v.to_string_lossy().into_owned(),
                    )
                })
                .collect(),
            host: Host::process()?,
        })
    }
}

fn name_regex() -> Option<&'static PyRegex> {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    RE.get_or_init(|| PyRegex::new(r"^[a-z0-9][a-z0-9_-]{0,31}$", Flags::NONE).ok())
        .as_ref()
}

fn time_regex() -> Option<&'static PyRegex> {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    RE.get_or_init(|| PyRegex::new(r"([01]\d|2[0-3]):[0-5]\d", Flags::NONE).ok())
        .as_ref()
}

/// `_NAME_RE.match(name)`: `re.match` with `$`, which also accepts a trailing newline.
fn name_ok(name: &str) -> bool {
    name_regex().is_some_and(|re| matches!(re.match_(name), Ok(Some(_))))
}

/// `re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t)` (`\d` is any Unicode decimal digit).
fn time_ok(t: &str) -> bool {
    time_regex().is_some_and(|re| matches!(re.fullmatch(t), Ok(Some(_))))
}

fn is_int(v: Option<&Value>) -> Option<&pyjson::PyInt> {
    match v {
        Some(Value::Int(n)) => Some(n),
        _ => None,
    }
}

fn int_i64(v: Option<&Value>) -> Option<i64> {
    is_int(v).and_then(pyjson::PyInt::to_i64)
}

/// `_str_list`.
fn str_list(value: &Value, field: &str) -> Result<Vec<String>, ConfigError> {
    match value {
        Value::Str(s) => Ok(vec![s.clone()]),
        Value::Array(items) => {
            let mut out = Vec::with_capacity(items.len());
            for v in items {
                match v {
                    Value::Str(s) => out.push(s.clone()),
                    _ => return invalid(format!("{field} must be a list of strings")),
                }
            }
            Ok(out)
        }
        _ => invalid(format!("{field} must be a list of strings")),
    }
}

/// `_check_flags`.
fn check_flags(args: &[String], field: &str) -> Result<(), ConfigError> {
    for a in args {
        let flag = a.split('=').next().unwrap_or("");
        if FORBIDDEN_FLAGS.contains(&flag) {
            return invalid(format!(
                "{field} must not contain {flag} (the bridge controls permissions)"
            ));
        }
    }
    Ok(())
}

/// `_positive_int`, saturating where Python's integer does not fit.
fn positive_int(value: Option<&Value>, default: u64, field: &str) -> Result<u64, ConfigError> {
    let Some(v) = value else { return Ok(default) };
    match v {
        Value::Int(n) if !n.is_negative() && n.digits() != "0" => {
            Ok(n.to_u64().unwrap_or(u64::MAX))
        }
        _ => invalid(format!("{field} must be a positive integer")),
    }
}

/// `_telegram_api`.
fn telegram_api(raw: Option<&Value>) -> Result<String, ConfigError> {
    let Some(raw) = raw else {
        return Ok(DEFAULT_TELEGRAM_API.to_owned());
    };
    let Value::Str(s) = raw else {
        return invalid("telegram_api must be an https:// URL");
    };
    if !s.starts_with("https://") {
        return invalid("telegram_api must be an https:// URL");
    }
    match urlcheck::check(s) {
        UrlVerdict::Ok => Ok(s.clone()),
        UrlVerdict::NotValid => invalid("telegram_api is not a valid URL"),
        UrlVerdict::Refused => invalid(
            "telegram_api must be https://HOST[:PORT][/PATH], without credentials, query or spaces",
        ),
    }
}

/// `_parse_groups`.
fn parse_groups(raw: &Value, place: &str) -> Result<Vec<Group>, ConfigError> {
    let Value::Array(items) = raw else {
        return invalid(format!(
            "{place}: groups must be a list of [[profiles.groups]] tables"
        ));
    };
    let mut groups: Vec<Group> = Vec::new();
    for (j, g) in items.iter().enumerate() {
        let gw = format!("{place} groups[{j}]");
        let Value::Table(g) = g else {
            return invalid(format!("{gw} must be a table"));
        };
        let chat = g.get("chat_id");
        let chat_id = match chat {
            Some(Value::Int(n)) => n.to_i64().filter(|c| *c < 0),
            _ => None,
        };
        // Python also accepts a negative id beyond 64 bits; the Rust type cannot hold it (see the module notes)
        let Some(chat_id) = chat_id else {
            return invalid(format!(
                "{gw}: chat_id must be the group's (negative) Telegram chat ID"
            ));
        };
        let name = match g.get("name") {
            Some(Value::Str(s)) if name_ok(s) => s.clone(),
            _ => {
                return invalid(format!(
                    "{gw}: name must be lowercase letters, digits, '-' or '_'"
                ));
            }
        };
        let batch_seconds = match g.get("batch_seconds") {
            None => 5.0,
            Some(Value::Int(n)) => match n.to_i64().filter(|b| (0..=300).contains(b)) {
                Some(b) => b as f64,
                None => return invalid(format!("{gw}: batch_seconds must be between 0 and 300")),
            },
            Some(Value::Float(f)) if (0.0..=300.0).contains(f) => *f,
            Some(_) => return invalid(format!("{gw}: batch_seconds must be between 0 and 300")),
        };
        let fresh_session = match g.get("fresh_session") {
            None => true,
            Some(Value::Bool(b)) => *b,
            Some(_) => return invalid(format!("{gw}: fresh_session must be true or false")),
        };
        if name.starts_with("watch-") || name == "private" {
            return invalid(format!(
                "{gw}: group names can't be 'private' or start with 'watch-' (used for logs)"
            ));
        }
        if groups
            .iter()
            .any(|x| x.chat_id == chat_id || x.name == name)
        {
            return invalid(format!("{gw}: duplicate group chat_id or name"));
        }
        groups.push(Group {
            chat_id,
            name,
            batch_seconds,
            fresh_session,
        });
    }
    Ok(groups)
}

/// `_parse_watchers`.
fn parse_watchers(raw: &Value, place: &str) -> Result<Vec<Watcher>, ConfigError> {
    let Value::Array(items) = raw else {
        return invalid(format!(
            "{place}: watchers must be a list of [[profiles.watchers]] tables"
        ));
    };
    let mut out: Vec<Watcher> = Vec::new();
    for (j, w) in items.iter().enumerate() {
        let ww = format!("{place} watchers[{j}]");
        let Value::Table(w) = w else {
            return invalid(format!("{ww} must be a table"));
        };
        let name = match w.get("name") {
            Some(Value::Str(s)) if name_ok(s) => s.clone(),
            _ => {
                return invalid(format!(
                    "{ww}: name must be lowercase letters, digits, '-' or '_'"
                ));
            }
        };
        let kind = match w.get("kind") {
            Some(Value::Str(s)) if WATCHER_KINDS.contains(&s.as_str()) => s.clone(),
            _ => {
                return invalid(format!(
                    "{ww}: kind must be one of {}",
                    WATCHER_KINDS.join(", ")
                ));
            }
        };
        let is_schedule = kind == "schedule";
        let query = match w.get("query") {
            None => String::new(),
            Some(Value::Str(s)) => s.clone(),
            Some(_) => {
                return invalid(format!(
                    "{ww}: query is required (gmail search, Todoist filter, Telegram chat or YouTube channels)"
                ));
            }
        };
        if !is_schedule && strs::strip(&query).is_empty() {
            return invalid(format!(
                "{ww}: query is required (gmail search, Todoist filter, Telegram chat or YouTube channels)"
            ));
        }
        let every = match w.get("every_minutes") {
            None => 10.0,
            Some(Value::Int(n)) => match n.to_i64().filter(|e| (1..=1440).contains(e)) {
                Some(e) => e as f64,
                None => return invalid(format!("{ww}: every_minutes must be between 1 and 1440")),
            },
            Some(Value::Float(f)) if (1.0..=1440.0).contains(f) => *f,
            Some(_) => return invalid(format!("{ww}: every_minutes must be between 1 and 1440")),
        };
        if !is_schedule && (w.contains_key("at") || w.contains_key("days")) {
            return invalid(format!("{ww}: at/days only apply to kind = \"schedule\""));
        }
        let tools = match w.get("allowed_tools") {
            None => None,
            Some(v) => Some(str_list(v, &format!("{ww}.allowed_tools"))?),
        };
        if let Some(t) = &tools
            && t.iter()
                .any(|t| matches!(strs::strip(t), "Bash" | "Bash(*)" | "Bash(:*)" | "Bash()"))
        {
            return invalid(format!(
                "{ww}: a bare Bash rule lets a watcher run any command (watchers read outside \
                 content); list the commands, e.g. \"Bash(todoist:*)\""
            ));
        }
        let at = match w.get("at") {
            None => Vec::new(),
            Some(v) => str_list(v, &format!("{ww}.at"))?,
        };
        if is_schedule {
            if at.is_empty() {
                return invalid(format!("{ww}: a schedule needs at = [\"HH:MM\", ...]"));
            }
            for t in &at {
                if !time_ok(t) {
                    return invalid(format!(
                        "{ww}: bad time {} (use HH:MM, 24-hour)",
                        watch_spec::py::repr(t)
                    ));
                }
            }
        }
        let days: Vec<String> = match w.get("days") {
            None => DAYS.iter().map(|d| (*d).to_owned()).collect(),
            Some(v) => str_list(v, &format!("{ww}.days"))?
                .iter()
                .map(|d| strs::lower(d).chars().take(3).collect::<String>())
                .collect(),
        };
        if days.is_empty() || days.iter().any(|d| !DAYS.contains(&d.as_str())) {
            return invalid(format!("{ww}: days must be from {}", DAYS.join(", ")));
        }
        if out.iter().any(|x| x.name == name) {
            return invalid(format!("{ww}: duplicate watcher name"));
        }
        out.push(Watcher {
            name,
            kind,
            query: strs::strip(&query).to_owned(),
            every_minutes: every,
            at,
            days,
            allowed_tools: tools,
        });
    }
    Ok(out)
}

/// `_parse_tools`.
fn parse_tools(raw: Option<&Value>) -> Result<Tools, ConfigError> {
    let Some(raw) = raw else {
        return Ok(Tools::default());
    };
    let Value::Table(t) = raw else {
        return invalid("[tools] must be a table");
    };
    let approvals = match t.get("approvals") {
        None => false,
        Some(Value::Bool(b)) => *b,
        Some(_) => return invalid("tools.approvals must be true or false"),
    };
    let defaults = Tools::default();
    let pick = |key: &str, default: &str| -> Option<String> {
        match t.get(key) {
            None => Some(default.to_owned()),
            Some(Value::Str(s)) => Some(s.clone()),
            Some(_) => None,
        }
    };
    let (sock, tg, pkg) = (
        pick("socket", &defaults.socket),
        pick("tg_reader_socket", &defaults.tg_reader_socket),
        pick("pkg_socket", &defaults.pkg_socket),
    );
    let (Some(socket), Some(tg_reader_socket), Some(pkg_socket)) = (sock, tg, pkg) else {
        return invalid("tools sockets must be paths");
    };
    Ok(Tools {
        socket,
        tg_reader_socket,
        approvals,
        pkg_socket,
    })
}

/// The `resolve` closure of `load_config`: `Path(p).expanduser()`, then itself when absolute, else `(base / q).resolve()`.
fn resolve(value: &Value, base: &[u8], host: &Host) -> Result<PathBuf, ConfigError> {
    use std::os::unix::ffi::OsStrExt;
    let Value::Str(p) = value else {
        return Err(Crash {
            error_type: "TypeError",
            message: format!(
                "argument should be a str or an os.PathLike object where __fspath__ returns a str, not '{}'",
                value.type_name()
            ),
        }
        .into());
    };
    let q = pathlib::expanduser(p, host)?;
    if pathlib::is_absolute(&q) {
        return Ok(PathBuf::from(q));
    }
    let mut joined = base.to_vec();
    joined.push(b'/');
    joined.extend_from_slice(q.as_bytes());
    let real = pathlib::resolve(&joined, host)?;
    Ok(PathBuf::from(std::ffi::OsStr::from_bytes(&real)))
}

/// `load_config(path, environ)`.
///
/// # Errors
/// [`ConfigError::Invalid`] for what Python's `ConfigError` says, [`ConfigError::Crash`] for what it does not catch.
pub fn load_config(path: &str, env: &LoadEnv) -> Result<Config, ConfigError> {
    use std::os::unix::ffi::OsStrExt;
    let host = &env.host;
    let expanded = pathlib::expanduser(path, host)?;
    let real = pathlib::resolve(expanded.as_bytes(), host)?;
    let path = PathBuf::from(std::ffi::OsStr::from_bytes(&real));
    if !pathlib::is_file(&path) {
        return invalid(format!("config file not found: {}", path.display()));
    }
    let bytes = std::fs::read(&path).map_err(|e| Crash {
        error_type: if e.kind() == std::io::ErrorKind::PermissionDenied {
            "PermissionError"
        } else {
            "OSError"
        },
        message: {
            let (n, text) = pathlib::os_error_parts(&e);
            format!(
                "[Errno {n}] {text}: {}",
                watch_spec::py::repr(&path.to_string_lossy())
            )
        },
    })?;
    let text = String::from_utf8(bytes).map_err(|e| {
        let u = e.utf8_error();
        let at = u.valid_up_to();
        let byte = e.as_bytes().get(at).copied().unwrap_or(0);
        Crash {
            error_type: "UnicodeDecodeError",
            message: format!(
                "'utf-8' codec can't decode byte 0x{byte:02x} in position {at}: invalid start byte"
            ),
        }
    })?;
    // main -> load_config -> tomllib.load -> tomllib.loads, under the interpreter's first frame
    let raw = match pytoml::loads_at(&text, 4) {
        Ok(t) => t,
        Err(pytoml::LoadError::Decode(m)) => {
            return invalid(format!("{}: {m}", path.display()));
        }
        Err(pytoml::LoadError::Python {
            error_type,
            message,
        }) => {
            return Err(Crash {
                error_type,
                message,
            }
            .into());
        }
    };
    let base: Vec<u8> = path
        .parent()
        .map_or_else(|| b"/".to_vec(), |p| p.as_os_str().as_bytes().to_vec());
    build(&raw, &base, env)
}

/// The rest of `load_config`, from the parsed document.
fn build(raw: &Table, base: &[u8], env: &LoadEnv) -> Result<Config, ConfigError> {
    let host = &env.host;
    let default_command = Value::Array(vec![Value::Str("claude".to_owned())]);
    let claude_command = str_list(
        raw.get("claude_command").unwrap_or(&default_command),
        "claude_command",
    )?;
    if claude_command.is_empty() {
        return invalid("claude_command must not be empty");
    }
    check_flags(&claude_command, "claude_command")?;

    let profiles_raw = match raw.get("profiles") {
        Some(Value::Array(a)) if !a.is_empty() => a,
        _ => return invalid("config needs at least one [[profiles]] block"),
    };

    let mut profiles: Vec<Profile> = Vec::new();
    let mut seen_names: HashSet<String> = HashSet::new();
    let mut seen_tokens: HashSet<String> = HashSet::new();
    for (i, p) in profiles_raw.iter().enumerate() {
        let mut place = format!("profiles[{i}]");
        let Value::Table(p) = p else {
            return invalid(format!("{place} must be a table"));
        };
        let name = match p.get("name") {
            Some(Value::Str(s)) if name_ok(s) => s.clone(),
            _ => {
                return invalid(format!(
                    "{place}.name must be lowercase letters, digits, '-' or '_'"
                ));
            }
        };
        place = format!("profile '{name}'");
        if !seen_names.insert(name.clone()) {
            return invalid(format!("duplicate profile name '{name}'"));
        }

        let token_env = match p.get("bot_token_env") {
            Some(Value::Str(s)) if !s.is_empty() => s.clone(),
            _ => return invalid(format!("{place}: bot_token_env is required")),
        };
        let token = env
            .vars
            .get(&token_env)
            .map_or("", |v| strs::strip(v))
            .to_owned();
        if token.is_empty() {
            return invalid(format!(
                "{place}: environment variable {token_env} is not set"
            ));
        }
        if !seen_tokens.insert(token.clone()) {
            return invalid(format!("{place}: two profiles use the same bot token"));
        }

        let owners_err = || {
            invalid::<Vec<i64>>(format!(
                "{place}: owner_ids must be a non-empty list of Telegram user IDs"
            ))
        };
        let owner_ids: BTreeSet<i64> = match p.get("owner_ids") {
            Some(Value::Array(a)) if !a.is_empty() => {
                let mut set = BTreeSet::new();
                for o in a {
                    // beyond 64 bits: refused here, accepted by Python (see the module notes)
                    match int_i64(Some(o)) {
                        Some(n) => {
                            set.insert(n);
                        }
                        None => {
                            owners_err()?;
                        }
                    }
                }
                set
            }
            _ => {
                owners_err()?;
                BTreeSet::new()
            }
        };

        let model = match p.get("model") {
            None => None,
            Some(Value::Str(s)) if !s.is_empty() => Some(s.clone()),
            Some(_) => return invalid(format!("{place}: model must be a string")),
        };

        let extra_args = match p.get("extra_args") {
            None => Vec::new(),
            Some(v) => str_list(v, &format!("{place}.extra_args"))?,
        };
        check_flags(&extra_args, &format!("{place}: extra_args"))?;

        let empty = Value::Array(Vec::new());
        let groups = parse_groups(p.get("groups").unwrap_or(&empty), &place)?;
        let watchers = parse_watchers(p.get("watchers").unwrap_or(&empty), &place)?;
        let timezone = match p.get("timezone") {
            None => "UTC".to_owned(),
            Some(Value::Str(s)) if zone::zone(s).is_ok() => s.clone(),
            Some(v) => {
                return invalid(format!(
                    "{place}: unknown timezone {} (e.g. \"Europe/Athens\")",
                    watch_spec::py::repr_value(&v.to_json())
                ));
            }
        };
        let ask_permissions = match p.get("ask_permissions") {
            None => false,
            Some(Value::Bool(b)) => *b,
            Some(_) => return invalid(format!("{place}: ask_permissions must be true or false")),
        };

        // Python builds `Profile(...)` now: `workspace` (which may raise a TypeError) comes before `allowed_tools`
        let default_ws = Value::Str(format!("profiles/{name}"));
        let workspace = resolve(p.get("workspace").unwrap_or(&default_ws), base, host)?;
        let default_tools = Value::Array(
            DEFAULT_ALLOWED_TOOLS
                .iter()
                .map(|t| Value::Str((*t).to_owned()))
                .collect(),
        );
        let allowed_tools = str_list(
            p.get("allowed_tools").unwrap_or(&default_tools),
            &format!("{place}.allowed_tools"),
        )?;

        profiles.push(Profile {
            name,
            bot_token_env: token_env,
            bot_token: token,
            owner_ids: owner_ids.into_iter().collect(),
            workspace,
            model,
            allowed_tools,
            extra_args,
            groups,
            watchers,
            timezone,
            ask_permissions,
        });
    }

    let tools = parse_tools(raw.get("tools"))?;
    let owners: BTreeSet<i64> = profiles
        .iter()
        .flat_map(|p| p.owner_ids.iter().copied())
        .collect();
    if tools.approvals && owners.len() != 1 {
        return invalid("[tools] approvals = true needs exactly one owner across all profiles");
    }

    // the arguments of `Config(...)`, in Python's order
    let default_db = Value::Str("data/bridge.sqlite3".to_owned());
    let db_path = resolve(raw.get("db_path").unwrap_or(&default_db), base, host)?;
    let max_concurrent_runs =
        positive_int(raw.get("max_concurrent_runs"), 2, "max_concurrent_runs")?;
    let run_timeout_seconds =
        positive_int(raw.get("run_timeout_seconds"), 1800, "run_timeout_seconds")?;
    let claude_settings = match raw.get("claude_settings") {
        None => None,
        Some(Value::Str(s)) if !s.is_empty() => {
            let path = resolve(&Value::Str(s.clone()), base, host)?;
            if !pathlib::is_file(&path) {
                return invalid(format!("claude_settings: {} not found", path.display()));
            }
            Some(path)
        }
        Some(_) => return invalid("claude_settings must be a path"),
    };
    let telegram_api = telegram_api(raw.get("telegram_api"))?;

    Ok(Config {
        claude_command,
        db_path,
        max_concurrent_runs,
        run_timeout_seconds,
        profiles,
        tools,
        claude_settings,
        telegram_api,
    })
}
