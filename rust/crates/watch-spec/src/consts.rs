//! The constant tables of `src/ampi_tools/watch_spec.py` (module level), same names, same order.

use std::collections::HashMap;
use std::sync::LazyLock;

use crate::pat::Pat;

// --- limits and names -----------------------------------------------------------------------------------

/// `watch_spec.MAX_FILE`.
pub const MAX_FILE: usize = 256 * 1024;
/// `watch_spec.MAX_SNAPSHOT`.
pub const MAX_SNAPSHOT: usize = 2 * 1024 * 1024;
/// `watch_spec.MAX_FILES`.
pub const MAX_FILES: usize = 60;
/// `watch_spec.MAX_STEPS`.
pub const MAX_STEPS: usize = 30;
/// `watch_spec.DAYS`.
pub const DAYS: [&str; 7] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
/// `watch_spec.SNAPSHOT_DIRS`.
pub const SNAPSHOT_DIRS: [&str; 4] = ["scripts", "prompts", "templates", "lib"];
/// `watch_spec.MODELS`.
pub const MODELS: [&str; 3] = ["haiku", "sonnet", "opus"];
/// `watch_spec.STEP_TYPES`.
pub const STEP_TYPES: [&str; 5] = ["script", "llm", "adapter", "notify", "web"];
/// `watch_spec.COND_FORMS`.
pub const COND_FORMS: [&str; 6] = ["equals", "in", "not_in", "exists", "true", "false"];
/// `watch_spec.CHECKOUT_LIMIT_KEYS`.
pub const CHECKOUT_LIMIT_KEYS: [&str; 5] = ["max_amount", "per_week", "per_month", "card", "item"];
/// `watch_spec.SOCIAL_PREFIXES`.
pub const SOCIAL_PREFIXES: [&str; 4] = ["igweb.", "thweb.", "igapp.", "thapp."];

/// `op.startswith(SOCIAL_PREFIXES)`.
#[must_use]
pub fn is_social_op(op: &str) -> bool {
    SOCIAL_PREFIXES.iter().any(|p| op.starts_with(p))
}

/// `watch_spec.LIMIT_DEFAULTS` and `LIMIT_RANGES`: name, default, (lowest, highest).
pub const LIMITS: [(&str, i64, (f64, f64)); 4] = [
    ("runs_per_day", 200, (1.0, 5000.0)),
    ("llm_calls_per_day", 50, (0.0, 500.0)),
    ("actions_per_day", 50, (0.0, 1000.0)),
    ("run_timeout", 300, (10.0, 3600.0)),
];

/// `watch_spec.RISK_ICON`.
#[must_use]
pub fn risk_icon(level: &str) -> Option<&'static str> {
    match level {
        "low" => Some("\u{1F7E2}"),
        "medium" => Some("\u{1F7E1}"),
        "high" => Some("\u{1F534}"),
        _ => None,
    }
}

// --- the patterns (Python source text) -------------------------------------------------------------------

/// `watch_spec.NAME_RE`.
pub static NAME_RE: Pat = Pat::new(r"^[a-z0-9][a-z0-9_-]{0,39}$");
/// `watch_spec.STEP_ID_RE`.
pub static STEP_ID_RE: Pat = Pat::new(r"^[a-z][a-z0-9_]{0,31}$");
/// `watch_spec.PATH_RE`.
pub static PATH_RE: Pat =
    Pat::new(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}(/[A-Za-z0-9_][A-Za-z0-9._-]{0,63}){0,3}$");
/// `watch_spec.TIME_RE`.
pub static TIME_RE: Pat = Pat::new(r"^([01]\d|2[0-3]):[0-5]\d$");
/// `watch_spec.MODEL_ID_RE`.
pub static MODEL_ID_RE: Pat = Pat::new(r"^claude-[a-z0-9.-]{3,60}$");
/// `watch_spec.HIDDEN_RE`.
pub static HIDDEN_RE: Pat =
    Pat::new(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]");
/// `watch_spec.FIELD_RE`.
pub static FIELD_RE: Pat = Pat::new(r"^(text|int|number|bool)(?::(\d{1,5}))?(\?)?$");
/// `watch_spec.LIST_RE`.
pub static LIST_RE: Pat = Pat::new(r"^list\[(text|int|number)(?::(\d{1,4}))?\]:(\d{1,3})(\?)?$");
/// `watch_spec.ENUM_RE`.
pub static ENUM_RE: Pat =
    Pat::new(r"^enum\[([A-Za-z0-9_ -]{1,40}(?:\|[A-Za-z0-9_ -]{1,40}){0,19})\](\?)?$");
/// `watch_spec.REF_RE`.
pub static REF_RE: Pat =
    Pat::new(r"\{\{\s*((?:item|steps|run|watcher)(?:\.[A-Za-z0-9_-]{1,40}){0,6})\s*\}\}");
/// `watch_spec.WHOLE_REF_RE`.
pub static WHOLE_REF_RE: Pat =
    Pat::new(r"^\s*\{\{\s*((?:item|steps|run|watcher)(?:\.[A-Za-z0-9_-]{1,40}){0,6})\s*\}\}\s*$");
/// `watch_spec.AGENT_TOOL_RE`.
pub static AGENT_TOOL_RE: Pat = Pat::new(
    r"^(Read|Glob|Grep|WebSearch|WebFetch|Skill|Edit|Write|Bash\([a-z][a-z0-9-]{0,30}:\*\))$",
);
/// `watch_spec.AGENT_CHANGING_TOOLS`.
pub static AGENT_CHANGING_TOOLS: Pat = Pat::new(r"^(Edit|Write|Bash\(.*\))$");

/// `check_when`'s path pattern (`watch_spec.py:486`).
pub static WHEN_PATH_RE: Pat = Pat::new(r"(item|steps|run)(\.[A-Za-z0-9_-]{1,40}){1,6}");
/// `_trigger`'s package-name pattern (`:546`).
pub static APP_RE: Pat = Pat::new(r"[A-Za-z][A-Za-z0-9_]{0,60}(\.[A-Za-z0-9_]{1,60}){1,8}");
/// `_trigger`'s denylist of Telegram clients (`:547`), searched in the lower-cased package name.
pub static TELEGRAM_APP_RE: Pat =
    Pat::new(r"telegram|challegram|nekogram|nekox|nagram|exteragram|ayugram|telegraph");
/// `_trigger` and `_step`: a fixed https address (`:550`, `:718`).
pub static HTTPS_URL_RE: Pat = Pat::new(r"https://[^\s{}]{4,490}");
/// `_declared_action`'s checkout site (`:589`).
pub static CHECKOUT_SITE_RE: Pat = Pat::new(r"https://[a-z0-9.-]{3,253}(:\d{1,5})?");
/// `_declared_action`'s card name (`:596`).
pub static CARD_RE: Pat = Pat::new(r"[a-z][a-z0-9-]{0,30}");
/// `_step`'s `lib/` run path (`:636`).
pub static RUN_LIB_RE: Pat = Pat::new(r"lib/([a-z][a-z0-9_]{0,40})(?:\.py)?");
/// `_step`'s `scripts/` run path (`:638`).
pub static RUN_SCRIPTS_RE: Pat = Pat::new(r"scripts/([A-Za-z0-9_][A-Za-z0-9_-]{0,40})(?:\.py)?");
/// `_step`'s Bash tool name (`:677`).
pub static BASH_NAME_RE: Pat = Pat::new(r"Bash\(([a-z0-9-]+):\*\)");
/// `_step`'s adapter operation name (`:691`).
pub static OP_RE: Pat = Pat::new(r"[a-z]+\.[a-z_]+");
/// `parse`'s `uses` entry (`:793`).
pub static USES_RE: Pat = Pat::new(r"[a-z][a-z0-9-]{0,30}(\.[a-z0-9_]{1,20}){0,2}");

// --- operations ------------------------------------------------------------------------------------------

/// `OpInfo.level`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Level {
    /// Changes something, reversible or contained.
    Medium,
    /// Sends to people, publishes, deletes, pays, reveals personal data.
    High,
}

impl Level {
    /// `"medium"` or `"high"`.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Level::Medium => "medium",
            Level::High => "high",
        }
    }
}

/// `watch_spec.OpInfo`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OpInfo {
    /// Risk of the operation itself.
    pub level: Level,
    /// Arguments that decide where data goes.
    pub route: &'static [&'static str],
    /// Arguments that pick which existing thing is changed.
    pub subject: &'static [&'static str],
}

const fn op(
    level: Level,
    route: &'static [&'static str],
    subject: &'static [&'static str],
) -> OpInfo {
    OpInfo {
        level,
        route,
        subject,
    }
}

use Level::{High as H, Medium as M};

/// `watch_spec.WRITE_OPS`, in file order.
pub static WRITE_OPS: &[(&str, OpInfo)] = &[
    ("todoist.add", op(M, &["project", "section", "parent"], &[])),
    ("todoist.add_project", op(M, &[], &[])),
    ("todoist.add_section", op(M, &["project"], &[])),
    ("todoist.add_label", op(M, &[], &[])),
    ("todoist.comment", op(M, &[], &["id"])),
    ("todoist.attach", op(M, &[], &["id"])),
    ("todoist.update", op(M, &[], &["id"])),
    (
        "todoist.move",
        op(M, &["project", "section", "parent"], &["id"]),
    ),
    ("todoist.complete", op(M, &[], &["id"])),
    ("todoist.reopen", op(M, &[], &["id"])),
    ("todoist.delete", op(H, &[], &["id"])),
    ("gmail.label", op(M, &[], &["id", "ids"])),
    ("gmail.archive", op(M, &[], &["id", "ids"])),
    ("gmail.mark_read", op(M, &[], &["id", "ids"])),
    ("gmail.mark_unread", op(M, &[], &["id", "ids"])),
    ("gmail.star", op(M, &[], &["id", "ids"])),
    ("gmail.unstar", op(M, &[], &["id", "ids"])),
    ("gmail.untrash", op(M, &[], &["id", "ids"])),
    ("gmail.draft", op(M, &[], &["to", "cc", "reply_to"])),
    ("gmail.send", op(H, &["to", "cc", "reply_to"], &[])),
    ("gmail.send_draft", op(H, &[], &["id"])),
    ("gmail.trash", op(H, &[], &["id", "ids"])),
    ("gmail.delete_label", op(H, &[], &["name"])),
    ("youtube.new_playlist", op(M, &[], &[])),
    ("youtube.add", op(M, &["playlist", "playlist_name"], &[])),
    ("youtube.remove", op(H, &["playlist", "playlist_name"], &[])),
    ("youtube.subscribe", op(H, &["channel"], &[])),
    ("youtube.unsubscribe", op(H, &["channel"], &[])),
    ("calendar.add", op(M, &["attendees", "calendar"], &[])),
    ("calendar.change", op(M, &["attendees"], &["event"])),
    ("calendar.cancel", op(H, &[], &["event"])),
    ("calendar.respond", op(M, &[], &["event"])),
    ("contacts.add", op(M, &[], &[])),
    ("contacts.change", op(M, &[], &["contact"])),
    ("sheets.create", op(M, &[], &[])),
    ("sheets.append", op(M, &[], &["spreadsheet", "range"])),
    ("sheets.update", op(M, &[], &["spreadsheet", "range"])),
    ("docs.create", op(M, &[], &[])),
    ("docs.append", op(M, &[], &["doc"])),
    ("threads.publish", op(H, &["reply_to"], &[])),
    ("threads.delete", op(H, &[], &["id"])),
    ("threads.hide", op(M, &[], &["id"])),
    ("threads.unhide", op(M, &[], &["id"])),
    ("instagram.reply", op(H, &["reply_to", "id"], &[])),
    ("instagram.delete_comment", op(H, &[], &["id"])),
    ("instagram.hide", op(M, &[], &["id"])),
    ("instagram.unhide", op(M, &[], &["id"])),
    ("telegram.send", op(M, &["chat"], &[])),
    ("telegram.edit", op(M, &[], &["chat", "message"])),
    ("telegram.annotate", op(M, &["chat"], &["message"])),
    (
        "telegram.delete",
        op(H, &[], &["chat", "message", "messages"]),
    ),
    ("telegram.mark_read", op(M, &["chat"], &["up_to"])),
    ("wolt.add", op(M, &["venue"], &[])),
    ("wolt.remove", op(M, &["venue"], &[])),
    ("device.open", op(M, &["app", "link"], &[])),
    ("device.install", op(M, &["app"], &[])),
    (
        "device.tap",
        op(M, &["app"], &["x", "y", "snapshot", "node", "label"]),
    ),
    (
        "device.press",
        op(M, &["app"], &["snapshot", "node", "label"]),
    ),
    (
        "device.type",
        op(M, &["app"], &["snapshot", "node", "label"]),
    ),
    ("device.swipe", op(M, &["app"], &[])),
    ("device.key", op(M, &[], &[])),
    ("device.remove", op(H, &["app"], &[])),
    ("device.settings", op(M, &["setting"], &[])),
    ("device.clear", op(H, &["app"], &[])),
    ("device.permission", op(H, &["app", "perm"], &[])),
    ("wolt.order", op(H, &["venue"], &[])),
    ("info.reveal", op(H, &[], &[])),
    ("info.collect", op(H, &[], &[])),
    ("checkout.open", op(H, &["site"], &[])),
    ("checkout.snapshot", op(H, &["site"], &[])),
    ("checkout.click", op(H, &["site"], &[])),
    ("checkout.type", op(H, &["site"], &[])),
    ("checkout.choose", op(H, &["site"], &[])),
    ("checkout.back", op(H, &["site"], &[])),
    ("checkout.close", op(H, &["site"], &[])),
    ("checkout.fill", op(H, &["site"], &[])),
    ("checkout.pay", op(H, &["site"], &[])),
    ("checkout.flow", op(H, &["flow"], &[])),
    ("checkout.submit", op(H, &["site"], &[])),
    ("igweb.comment", op(H, &["target", "comment"], &[])),
    ("igweb.like", op(H, &[], &["target", "comment"])),
    ("igweb.unlike", op(H, &[], &["target", "comment"])),
    ("igweb.follow", op(H, &[], &["user"])),
    ("igweb.unfollow", op(H, &[], &["user"])),
    ("igweb.delete_comment", op(H, &[], &["target", "comment"])),
    ("thweb.like", op(H, &[], &["target"])),
    ("thweb.unlike", op(H, &[], &["target"])),
    ("thweb.follow", op(H, &[], &["user"])),
    ("thweb.unfollow", op(H, &[], &["user"])),
    ("igapp.like", op(H, &[], &["app_post"])),
    ("igapp.unlike", op(H, &[], &["app_post"])),
    ("igapp.follow", op(H, &[], &["user"])),
    ("igapp.unfollow", op(H, &[], &["user"])),
    ("igapp.comment", op(H, &["app_post"], &[])),
    ("igapp.send", op(H, &["user"], &[])),
    ("thapp.like", op(H, &[], &["app_post"])),
    ("thapp.unlike", op(H, &[], &["app_post"])),
    ("thapp.follow", op(H, &[], &["user"])),
    ("thapp.unfollow", op(H, &[], &["user"])),
    ("thapp.publish", op(H, &[], &[])),
    ("thapp.reply", op(H, &["app_post"], &[])),
];

static WRITE_INDEX: LazyLock<HashMap<&'static str, &'static OpInfo>> =
    LazyLock::new(|| WRITE_OPS.iter().map(|(k, v)| (*k, v)).collect());

/// `WRITE_OPS.get(op)`.
#[must_use]
pub fn write_op(op: &str) -> Option<&'static OpInfo> {
    WRITE_INDEX.get(op).copied()
}

/// `watch_spec.is_write`.
#[must_use]
pub fn is_write(op: &str) -> bool {
    WRITE_INDEX.contains_key(op)
}

/// `watch_spec.SOCIAL_SESSION_READS`, sorted.
pub const SOCIAL_SESSION_READS: &[&str] = &[
    "igapp.feed",
    "igapp.post",
    "igapp.profile",
    "igapp.search",
    "igweb.feed",
    "igweb.post",
    "igweb.posts",
    "igweb.profile",
    "igweb.stories",
    "igweb.story",
    "thapp.feed",
    "thapp.post",
    "thapp.profile",
    "thapp.search",
    "thweb.feed",
    "thweb.post",
    "thweb.posts",
    "thweb.profile",
];

/// `watch_spec.SOCIAL_SESSION_WRITES`: the write operations that start with a social prefix, in `WRITE_OPS`
/// order.
#[must_use]
pub fn social_session_writes() -> Vec<&'static str> {
    WRITE_OPS
        .iter()
        .map(|(k, _)| *k)
        .filter(|k| is_social_op(k))
        .collect()
}

/// What `NOT_FOR_WATCHERS` lists by name (the rest of it is `SOCIAL_SESSION_READS` and `SOCIAL_SESSION_WRITES`).
pub const NOT_FOR_WATCHERS_OWN: &[&str] = &[
    "telegram.revoke",
    "telegram.permissions",
    "info.revoke",
    "approvals.list",
    "feeds.add",
    "feeds.remove",
    "info.fields",
    "info.reveal",
    "info.collect",
    "info.save_place",
    "payment.log",
    "checkout.submit",
    "checkout.flow",
    "checkout.flows",
    "gmail.download",
    "todoist.attach",
    "phone.status",
    "phone.notify",
    "phone.alarm",
    "phone.timer",
    "phone.alarms",
    "phone.cancel",
    "signin.test",
    "signin.fill",
    "signin.code",
    "signin.session",
    "signin.app",
    "signin.app_code",
    "signin.connect",
    "signin.connections",
    "signin.disconnect",
    "device.stop",
    "device.phones",
    "device.adopt",
    "device.clear",
    "device.permission",
    "wolt.add",
    "wolt.remove",
    "wolt.checkout",
    "wolt.order",
    "firefox.open",
    "firefox.search",
    "firefox.read",
    "firefox.follow",
    "firefox.back",
    "firefox.decline",
    "firefox.captcha",
];

/// `op in watch_spec.NOT_FOR_WATCHERS`.
#[must_use]
pub fn not_for_watchers(op: &str) -> bool {
    NOT_FOR_WATCHERS_OWN.contains(&op)
        || SOCIAL_SESSION_READS.contains(&op)
        || (is_social_op(op) && is_write(op))
}

/// `watch_spec.TEST_STUB_OPS`, sorted.
pub const TEST_STUB_OPS: &[&str] = &["igapp.dm", "igapp.inbox", "igweb.dm", "igweb.inbox"];

/// `watch_spec.SENDS_OUT`, sorted.
pub const SENDS_OUT: &[&str] = &[
    "calendar.add",
    "calendar.change",
    "device.open",
    "device.press",
    "device.swipe",
    "device.tap",
    "device.type",
    "telegram.send",
    "todoist.add",
    "todoist.add_section",
    "todoist.move",
    "youtube.add",
];

// --- triggers --------------------------------------------------------------------------------------------

/// One entry of `watch_spec.TRIGGERS`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TriggerInfo {
    /// The trigger type.
    pub name: &'static str,
    /// The field that identifies what is watched.
    pub source: Option<&'static str>,
    /// (default, minimum) minutes between checks.
    pub every: Option<(i64, i64)>,
}

const fn trig(
    name: &'static str,
    source: Option<&'static str>,
    every: Option<(i64, i64)>,
) -> TriggerInfo {
    TriggerInfo {
        name,
        source,
        every,
    }
}

/// `watch_spec.TRIGGERS`, in file order.
pub static TRIGGERS: [TriggerInfo; 11] = [
    trig("time.every", None, None),
    trig("time.at", None, None),
    trig("manual", None, None),
    trig("gmail.new", Some("query"), Some((5, 1))),
    trig("todoist.new", Some("filter"), Some((5, 1))),
    trig("telegram.new", Some("chat"), Some((2, 1))),
    trig("device.notification", Some("app"), Some((1, 1))),
    trig("youtube.new", Some("channels"), Some((60, 15))),
    trig("threads.reply", None, Some((30, 10))),
    trig("instagram.comment", None, Some((30, 10))),
    trig("web.change", Some("url"), Some((30, 10))),
];

/// `TRIGGERS[kind]`, `None` where Python raises `KeyError`.
#[must_use]
pub fn trigger_info(kind: &str) -> Option<&'static TriggerInfo> {
    TRIGGERS.iter().find(|t| t.name == kind)
}

// --- agent tools -----------------------------------------------------------------------------------------

/// `watch_spec.AGENT_FORBIDDEN_BASH`, sorted.
pub const AGENT_FORBIDDEN_BASH: &[&str] = &[
    "bash", "curl", "dash", "env", "node", "nohup", "perl", "pip", "python", "python3", "ruby",
    "sh", "su", "sudo", "timeout", "uv", "uvx", "watchers", "wget", "xargs", "zsh",
];

/// `watch_spec.PROPOSE_FORBIDDEN_BASH`, sorted.
pub const PROPOSE_FORBIDDEN_BASH: &[&str] = &[
    "at", "awk", "batch", "bun", "busybox", "command", "crontab", "deno", "eval", "exec", "find",
    "fish", "flock", "make", "nice", "npx", "php", "pipx", "script", "setsid", "stdbuf", "time",
    "watch",
];
