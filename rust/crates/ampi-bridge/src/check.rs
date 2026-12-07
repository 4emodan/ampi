//! `--check`: `main.check` (`src/assistant_bridge/main.py:79-104`).
//!
//! Prints, on stdout, in this order: the `claude --version` line, then per profile the Telegram line (`getMe`) and,
//! when the workspace has no `CLAUDE.md`, a note; then `OK` or `FAILED`. The exit status is 0 or 1. The bot token is
//! never printed (the Telegram client keeps it out of every error text).

use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use channel_telegram::api::{Api, Clock, DEFAULT_ATTEMPTS, DEFAULT_TIMEOUT, Http, Params};
use pytext::strs;

use crate::config::Config;
use crate::pathlib::{self, Crash};

/// `subprocess.run(..., timeout=60)`.
pub const VERSION_TIMEOUT: Duration = Duration::from_secs(60);

/// What `claude --version` came to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Version {
    /// `claude CLI: {stdout}`.
    Ok(String),
    /// `claude CLI: failed ({stderr})`.
    Failed(String),
    /// `claude CLI: not runnable ({error})`.
    NotRunnable(String),
}

/// `text=True`: the bytes decoded as UTF-8 with universal newlines.
fn decode(bytes: Vec<u8>) -> Result<String, Crash> {
    let text = String::from_utf8(bytes).map_err(|e| {
        let at = e.utf8_error().valid_up_to();
        let byte = e.as_bytes().get(at).copied().unwrap_or(0);
        Crash {
            error_type: "UnicodeDecodeError",
            message: format!(
                "'utf-8' codec can't decode byte 0x{byte:02x} in position {at}: invalid start byte"
            ),
        }
    })?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

fn drain<R: Read + Send + 'static>(mut r: R) -> std::thread::JoinHandle<Vec<u8>> {
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = r.read_to_end(&mut buf);
        buf
    })
}

/// `subprocess.run([*command, "--version"], capture_output=True, text=True, timeout=timeout)` and the three lines
/// `check` makes of it.
///
/// # Errors
/// What `check` does not catch: output that is not UTF-8, an argument with a NUL byte.
pub fn claude_version(command: &[String], timeout: Duration) -> Result<Version, Crash> {
    let Some((program, rest)) = command.split_first() else {
        return Ok(Version::NotRunnable(
            "[Errno 2] No such file or directory".to_owned(),
        ));
    };
    if command.iter().any(|a| a.contains('\0')) {
        return Err(Crash {
            error_type: "ValueError",
            message: "embedded null byte".to_owned(),
        });
    }
    let mut child = match Command::new(program)
        .args(rest)
        .arg("--version")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(e) => {
            let c = pathlib::crash_os("OSError", &e, Some(program));
            return Ok(Version::NotRunnable(c.message));
        }
    };
    let out = child.stdout.take().map(drain);
    let err = child.stderr.take().map(drain);
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break Some(s),
            Ok(None) => {}
            Err(e) => {
                let c = pathlib::crash_os("OSError", &e, Some(program));
                return Ok(Version::NotRunnable(c.message));
            }
        }
        if Instant::now() >= deadline {
            break None;
        }
        std::thread::sleep(Duration::from_millis(10));
    };
    let Some(status) = status else {
        let _ = child.kill();
        let _ = child.wait();
        let argv: Vec<String> = command
            .iter()
            .map(String::as_str)
            .chain(["--version"])
            .map(watch_spec::py::repr)
            .collect();
        return Ok(Version::NotRunnable(format!(
            "Command '[{}]' timed out after {} seconds",
            argv.join(", "),
            timeout.as_secs()
        )));
    };
    let stdout = decode(
        out.map(|h| h.join().unwrap_or_default())
            .unwrap_or_default(),
    )?;
    let stderr = decode(
        err.map(|h| h.join().unwrap_or_default())
            .unwrap_or_default(),
    )?;
    if status.success() {
        Ok(Version::Ok(strs::strip(&stdout).to_owned()))
    } else {
        Ok(Version::Failed(strs::strip(&stderr).to_owned()))
    }
}

/// Runs the check, writing to `out`. Returns the exit status.
///
/// # Errors
/// What Python lets crash: output that is not UTF-8, a `getMe` reply that is not an object.
pub async fn run(
    config: &Config,
    out: &mut dyn Write,
    http: Arc<dyn Http>,
    clock: Arc<dyn Clock>,
    version_timeout: Duration,
) -> Result<i32, Crash> {
    let mut ok = true;
    match claude_version(&config.claude_command, version_timeout)? {
        Version::Ok(v) => {
            let _ = writeln!(out, "claude CLI: {v}");
        }
        Version::Failed(e) => {
            let _ = writeln!(out, "claude CLI: failed ({e})");
            ok = false;
        }
        Version::NotRunnable(e) => {
            let _ = writeln!(out, "claude CLI: not runnable ({e})");
            ok = false;
        }
    }
    for p in &config.profiles {
        let api = Api::new(p.bot_token.clone(), Arc::clone(&http), Arc::clone(&clock));
        match api
            .call_py(
                "getMe",
                Params::new(),
                None,
                DEFAULT_TIMEOUT,
                DEFAULT_ATTEMPTS,
            )
            .await
        {
            Ok(me) => {
                let pyjson::Value::Dict(d) = &me else {
                    return Err(Crash {
                        error_type: "AttributeError",
                        message: format!("'{}' object has no attribute 'get'", python_class(&me)),
                    });
                };
                let username = d
                    .get(&pyjson::PyStr::from("username"))
                    .map_or_else(|| "None".to_owned(), watch_spec::py::str_of);
                let _ = writeln!(
                    out,
                    "profile {}: bot @{username}, workspace {}",
                    p.name,
                    p.workspace.display()
                );
            }
            Err(e) => {
                let _ = writeln!(out, "profile {}: Telegram error: {e}", p.name);
                ok = false;
            }
        }
        if !pathlib::is_file(&p.workspace.join("CLAUDE.md")) {
            let _ = writeln!(
                out,
                "profile {}: note: no CLAUDE.md in workspace (persona/instructions)",
                p.name
            );
        }
    }
    let _ = writeln!(out, "{}", if ok { "OK" } else { "FAILED" });
    let _ = out.flush();
    Ok(i32::from(!ok))
}

fn python_class(v: &pyjson::Value) -> &'static str {
    match v {
        pyjson::Value::Null => "NoneType",
        pyjson::Value::Bool(_) => "bool",
        pyjson::Value::Int(_) => "int",
        pyjson::Value::Float(_) => "float",
        pyjson::Value::Str(_) => "str",
        pyjson::Value::List(_) => "list",
        pyjson::Value::Dict(_) => "dict",
        pyjson::Value::Foreign(f) => f.type_name,
    }
}
