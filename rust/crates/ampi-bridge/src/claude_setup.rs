//! What the bot (`bot.py`) decides about a claude run before the runner starts it: which rules a run that handles
//! outside content may have, social mode's MCP setup, the pseudo-topic of a watcher.

use std::collections::BTreeMap;
use std::sync::OnceLock;

use pyjson::{Dict, DumpOptions, PyStr, Value};
use pytext::pyre::{Flags, PyRegex};
use pytext::strs;
use watch_spec::py;

/// Social-mode runs carry this origin; ampi-tools serves Instagram/Threads reads only to exactly it.
pub const SOCIAL_ORIGIN: &str = "forwarded:social";

/// `bot.EDIT_TOOLS`.
pub const EDIT_TOOLS: [&str; 4] = ["Edit", "Write", "MultiEdit", "NotebookEdit"];

/// `bot.SOCIAL_DENIED`: also passed as `--disallowedTools` to social runs.
pub const SOCIAL_DENIED: [&str; 13] = [
    "WebFetch",
    "WebSearch",
    "Bash",
    "Read",
    "Glob",
    "Grep",
    "Task",
    "Agent",
    "Skill",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
];

/// `bot.SOCIAL_COMMANDS`: the profile's exact opt-in rules, and the MCP tool each gives a social run.
pub const SOCIAL_COMMANDS: [(&str, &str); 2] = [
    ("Bash(instagram:*)", "instagram"),
    ("Bash(threads:*)", "threads"),
];

/// `bot.COMMAND_RUNNERS` (a frozenset): commands that run other commands, so any of them would let a run start
/// `browse` (and drop `AMPI_ORIGIN`). Sorted.
pub const COMMAND_RUNNERS: [&str; 36] = [
    "awk", "bash", "bun", "busybox", "command", "dash", "deno", "env", "eval", "exec", "find",
    "fish", "flock", "make", "nice", "node", "nohup", "npx", "perl", "php", "pipx", "python",
    "python3", "ruby", "script", "setsid", "sh", "stdbuf", "sudo", "time", "timeout", "uv", "uvx",
    "watch", "xargs", "zsh",
];

struct Browse {
    whole: PyRegex,
    first_word: PyRegex,
    words: PyRegex,
}

fn browse_regexes() -> Option<&'static Browse> {
    static RE: OnceLock<Option<Browse>> = OnceLock::new();
    RE.get_or_init(|| {
        Some(Browse {
            whole: PyRegex::new(r"\s*Bash\((.*)\)\s*", Flags::S).ok()?,
            first_word: PyRegex::new(r"[\s:]", Flags::NONE).ok()?,
            words: PyRegex::new(
                r"(^|[\s/])(browse|info|checkout|payment)([\s:]|$)",
                Flags::NONE,
            )
            .ok()?,
        })
    })
    .as_ref()
}

/// `is_browse_rule`: true for a Bash permission rule that would let Claude run the `browse` command (any spelling,
/// including a bare `Bash`, wildcards and wrappers like `env browse`). `\s` and `strip` are Python's.
#[must_use]
pub fn is_browse_rule(rule: &str) -> bool {
    if strs::strip(rule) == "Bash" {
        return true;
    }
    let Some(re) = browse_regexes() else {
        return false;
    };
    let Ok(Some(m)) = re.whole.fullmatch(rule) else {
        return false;
    };
    let inner = m.group(1).unwrap_or("");
    let stripped = strs::strip(inner);
    // re.split(r"[\s:]", stripped, maxsplit=1)[0]
    let first = match re.first_word.search(stripped) {
        Ok(Some(f)) => stripped.get(..f.byte_span().0).unwrap_or(stripped),
        _ => stripped,
    };
    // Also the owner's personal info, the checkout browser and payments (refused server-side for these runs too).
    matches!(re.words.search(inner), Ok(Some(_)))
        || first.contains('*')
        || first.is_empty()
        || COMMAND_RUNNERS.contains(&first.rsplit('/').next().unwrap_or(first))
}

/// `without_browse`: runs that handle outside content (watchers, groups) don't get the web browser. Order and
/// duplicates are kept.
#[must_use]
pub fn without_browse<S: AsRef<str>>(tools: &[S]) -> Vec<String> {
    tools
        .iter()
        .map(AsRef::as_ref)
        .filter(|t| !is_browse_rule(t))
        .map(str::to_owned)
        .collect()
}

/// `watcher_tools`: the watcher's own `allowed_tools` (`None` = the profile's) without browse rules; the profile's
/// own list also loses rules whose base name (the text before the first `(`) is WebFetch or WebSearch.
#[must_use]
pub fn watcher_tools<S: AsRef<str>, P: AsRef<str>>(
    watcher_allowed: Option<&[S]>,
    profile_tools: &[P],
) -> Vec<String> {
    match watcher_allowed {
        Some(own) => without_browse(own),
        None => {
            let kept: Vec<&str> = profile_tools
                .iter()
                .map(AsRef::as_ref)
                .filter(|t| !matches!(t.split('(').next().unwrap_or(""), "WebFetch" | "WebSearch"))
                .collect();
            without_browse(&kept)
        }
    }
}

/// `zlib.crc32` (IEEE 802.3, reflected, as an unsigned 32-bit number).
#[must_use]
pub fn crc32(data: &[u8]) -> u32 {
    const fn table() -> [u32; 256] {
        let mut t = [0u32; 256];
        let mut i = 0;
        while i < 256 {
            let mut c = i as u32;
            let mut k = 0;
            while k < 8 {
                c = if c & 1 != 0 {
                    0xEDB8_8320 ^ (c >> 1)
                } else {
                    c >> 1
                };
                k += 1;
            }
            t[i] = c;
            i += 1;
        }
        t
    }
    const TABLE: [u32; 256] = table();
    let mut c = 0xFFFF_FFFFu32;
    for &b in data {
        c = TABLE[usize::from(u8::try_from((c ^ u32::from(b)) & 0xFF).unwrap_or(0))] ^ (c >> 8);
    }
    c ^ 0xFFFF_FFFF
}

/// `watcher_thread_id`: a stable negative pseudo-topic id for a watcher's conversation (real topic ids are positive):
/// `-1 - crc32(name.encode()) % 1_000_000_000`.
#[must_use]
pub fn watcher_thread_id(name: &str) -> i64 {
    -1 - i64::from(crc32(name.as_bytes()) % 1_000_000_000)
}

/// Python's `UnicodeEncodeError` of `name.encode()` on a name with a lone surrogate.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EncodeError;

/// [`watcher_thread_id`] of a Python string, which may hold a lone surrogate (Python crashes then).
///
/// # Errors
/// [`EncodeError`] for a name with a lone surrogate.
pub fn watcher_thread_id_py(name: &PyStr) -> Result<i64, EncodeError> {
    name.as_str().map(watcher_thread_id).ok_or(EncodeError)
}

/// What `social_setup` gives: allowed tools, extra arguments, the run's extra environment.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SocialSetup {
    /// `mcp__social__<command>` for each opted-in command, in the profile's order (no dedupe).
    pub allowed: Vec<String>,
    /// `--mcp-config` and its JSON text.
    pub extra_args: Vec<String>,
    /// Claude Code's own memory feature would carry text into later conversations of this workspace; the second
    /// makes the run wait for the MCP server, else it can start without its only tools.
    pub env: BTreeMap<String, String>,
}

fn s(x: &str) -> Value {
    Value::str(x)
}

/// `social_setup`. `command` and `args` are what runs the social MCP server: Python's `sys.executable` with
/// `-I -m assistant_bridge.social_mcp`; the Rust bridge gives its own binary. `environ` is the bridge's environment
/// (only `AMPI_TOOLS_SOCKET` and `AMPI_WATCHERS_SOCKET` are read; empty is the same as missing).
#[must_use]
pub fn social_setup<S: AsRef<str>>(
    tools: &[S],
    command: &str,
    args: &[&str],
    environ: impl Fn(&str) -> Option<String>,
) -> SocialSetup {
    let commands: Vec<&str> = tools
        .iter()
        .filter_map(|t| {
            let t = strs::strip(t.as_ref());
            SOCIAL_COMMANDS
                .iter()
                .find(|(rule, _)| *rule == t)
                .map(|(_, c)| *c)
        })
        .collect();
    let mut env = Dict::new();
    py::set(&mut env, "AMPI_ORIGIN", s(SOCIAL_ORIGIN));
    py::set(&mut env, "AMPI_SOCIAL_TOOLS", s(&commands.join(",")));
    for k in ["AMPI_TOOLS_SOCKET", "AMPI_WATCHERS_SOCKET"] {
        if let Some(v) = environ(k).filter(|v| !v.is_empty()) {
            py::set(&mut env, k, s(&v));
        }
    }
    let server = py::obj(vec![
        ("command", s(command)),
        ("args", Value::List(args.iter().map(|a| s(a)).collect())),
        ("env", Value::Dict(env)),
    ]);
    let config = py::obj(vec![("mcpServers", py::obj(vec![("social", server)]))]);
    // json.dumps(config): the default separators and ensure_ascii. Nothing in it can fail to encode.
    let text = pyjson::dumps(&config, &DumpOptions::default()).unwrap_or_default();
    SocialSetup {
        allowed: commands
            .iter()
            .map(|c| format!("mcp__social__{c}"))
            .collect(),
        extra_args: vec!["--mcp-config".to_owned(), text],
        env: BTreeMap::from([
            ("CLAUDE_CODE_DISABLE_AUTO_MEMORY".to_owned(), "1".to_owned()),
            ("MCP_CONNECTION_NONBLOCKING".to_owned(), "0".to_owned()),
        ]),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crc32_is_zlib_s() {
        assert_eq!(crc32(b""), 0);
        assert_eq!(crc32(b"a"), 0xE8B7_BE43);
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
    }

    #[test]
    fn the_thread_id_is_negative() {
        assert_eq!(watcher_thread_id(""), -1);
        assert_eq!(watcher_thread_id("a"), -904_355_908);
    }
}
