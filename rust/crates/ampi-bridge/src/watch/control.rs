//! The socket behind the `watchers` command (`watchers.sock`). Port of `src/assistant_bridge/watch/control.py`. Who
//! calls is decided from the bridge's own process tree (the claude run the calling process descends from), never from
//! what the request says:
//!
//! - the owner's private chat runs: everything except `propose`;
//! - the builder run of watcher X: read commands, `validate X`, `test X`, `propose X`;
//! - a social-mode run of the owner's chat: only `run instagram-dms` (`instagram dms`: start the DM watcher, whose
//!   summary goes to the owner, never to the run);
//! - anything else (groups, forwarded messages, watcher runs, unknown processes): refused.
//!
//! **Where Python raises, there is no reply** (the connection is closed, the exception logged): a `build` without a name,
//! `validate` or `test` without a name, a `limit` or `items` that is not a number, a `cmd` that is a list or a dict.
//! They are ported as they are (docs/rust/stage2-bridge.md, section 24).

use std::collections::HashMap;
use std::io;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use permission_mcp::pytypes::{to_mapped, unmap};
use permission_mcp::utf8::decode_json_bytes;
use pyjson::{Dict, DumpOptions, Value};
use unix_rpc::Limits;
use unix_rpc::server::{DisconnectMode, Reply, Request, Server};
use watch_spec::py::{get, has, str_of, truthy};

use super::engine::{Engine, LOG, chars_head, lock, req, sv, take_dict};
use crate::registry::{Registry, Who, WhoKind};

/// `READ_CMDS`.
const READ_CMDS: [&str; 8] = [
    "list", "show", "runs", "logs", "space", "audit", "lib", "help",
];
/// `PRIVATE_CMDS`: `READ_CMDS | {...}`.
const PRIVATE_EXTRA: [&str; 6] = ["validate", "test", "build", "pause", "run", "retry"];
/// `LIMITED_CMDS`: in a topic the owner limited: what shows or fetches what watchers see could be exactly what is off
/// there.
const LIMITED_CMDS: [&str; 4] = ["list", "help", "lib", "pause"];
/// `BUILDER_CMDS`: the builder reads real items while testing and could be misled by them: it sees only its own watcher,
/// never run logs, saved data or the audit of any watcher.
const BUILDER_CMDS: [&str; 7] = ["list", "lib", "help", "show", "validate", "test", "propose"];
/// `DM_WATCHER`.
const DM_WATCHER: &str = "instagram-dms";
/// `SOCIAL_RUN_GAP`: seconds between two DM-watcher runs started from social mode.
const SOCIAL_RUN_GAP: Duration = Duration::from_secs(600);
/// `HELP`.
const HELP: &str = include_str!("help.txt");

/// `limit=1024 * 1024` and the 10 s of `wait_for(reader.readline(), 10)`.
const MAX_REQUEST: usize = 1024 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);

/// The control socket of the bridge (one for all the profiles).
pub struct Control {
    engines: HashMap<String, Arc<Engine>>,
    path: PathBuf,
    registry: Arc<Registry>,
    /// profile to when social mode last started the DM watcher.
    social_runs: Mutex<HashMap<String, Instant>>,
}

/// What a command ended with: its text, `SpecError` as "Invalid: ...", or Python's other exceptions (no reply).
enum Ended {
    Text(String),
    Invalid(String),
    Crash,
}

impl From<watch_spec::Error> for Ended {
    fn from(e: watch_spec::Error) -> Self {
        match e {
            watch_spec::Error::Spec(m) => Ended::Invalid(m),
            watch_spec::Error::Crash { .. } => Ended::Crash,
        }
    }
}

impl From<super::PyError> for Ended {
    fn from(_: super::PyError) -> Self {
        Ended::Crash
    }
}

fn not_ok(text: &str) -> Dict {
    req(vec![("ok", Value::Bool(false)), ("text", sv(text))])
}

/// `int(x or default)`: what Python does with the number a request gives; `Err` where it raises.
fn int_or(v: &Value, default: i64) -> Result<i64, ()> {
    if !truthy(v) {
        return Ok(default);
    }
    match v {
        Value::Int(n) => n.to_i64().ok_or(()),
        Value::Bool(b) => Ok(i64::from(*b)),
        Value::Float(f) if f.is_finite() => Ok(*f as i64),
        Value::Str(p) => super::pydt::int_of_str(&p.to_string_lossy())
            .map_err(|_| ())
            .and_then(|n| n.to_i64().ok_or(())),
        _ => Err(()),
    }
}

impl Control {
    /// `Control(engines, path)`.
    #[must_use]
    pub fn new(
        engines: HashMap<String, Arc<Engine>>,
        path: PathBuf,
        registry: Arc<Registry>,
    ) -> Arc<Self> {
        Arc::new(Self {
            engines,
            path,
            registry,
            social_runs: Mutex::new(HashMap::new()),
        })
    }

    /// `start`, the first half: removes whatever is at the path and binds the socket with mode 0700 (umask 0o077).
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

    /// The socket's path.
    #[must_use]
    pub fn path(&self) -> &std::path::Path {
        &self.path
    }

    /// Serves until `stop` completes (Python's `close()`: the listener closes; a request in flight is answered).
    ///
    /// # Errors
    /// The listener could not be used.
    pub async fn serve(
        self: &Arc<Self>,
        server: Server,
        stop: impl std::future::Future<Output = ()>,
    ) -> io::Result<()> {
        let me = Arc::clone(self);
        server
            .serve(
                DisconnectMode::Ignore,
                move |req, _gone| {
                    let me = Arc::clone(&me);
                    async move { me.handle(req).await }
                },
                stop,
            )
            .await
    }

    /// `_handle`: one connection.
    async fn handle(&self, request: Request) -> Reply {
        // `json.loads(line)`: a line that is not JSON closes the connection without a word
        let Some(parsed) = parse_line(&request.raw) else {
            return Reply::Close;
        };
        let pid = request.peer.map_or(-1, |p| i64::from(p.pid));
        let caller = self.registry.caller_of(pid);
        let who = Registry::who(caller.as_ref());
        let dict = take_dict(parsed).unwrap_or_default();
        let Some(reply) = self.dispatch(&dict, who).await else {
            return Reply::Close;
        };
        match pyjson::dumps(&Value::Dict(reply), &DumpOptions::no_ascii()) {
            Ok(mut text) => {
                text.push('\n');
                Reply::Raw(text.into_bytes())
            }
            Err(e) => {
                log::error!(target: LOG, "watchers command failed\n{e:?}");
                Reply::Close
            }
        }
    }

    /// `dispatch(req, who)`: the reply, or `None` where Python raises (the connection is closed).
    pub async fn dispatch(&self, request: &Dict, who: Option<Who>) -> Option<Dict> {
        let cmd = get(request, "cmd");
        let Some(who) = who else {
            return Some(not_ok(
                "The watchers command works only in the owner's private chat (or the watcher builder); not from groups, watchers or forwarded content.",
            ));
        };
        let cmd_is = |s: &str| matches!(cmd, Value::Str(p) if p.as_str() == Some(s));
        if who.kind == WhoKind::Social
            && (!cmd_is("run")
                || !matches!(get(request, "name"), Value::Str(p) if p.as_str() == Some(DM_WATCHER)))
        {
            return Some(not_ok(&format!(
                "In social mode only `instagram dms` (the {DM_WATCHER} watcher) can be started here."
            )));
        }
        // `cmd not in allowed`: a list or a dict is unhashable (TypeError, no reply)
        if matches!(cmd, Value::List(_) | Value::Dict(_)) {
            return None;
        }
        let name_in = |set: &[&str]| matches!(cmd, Value::Str(p) if p.as_str().is_some_and(|s| set.contains(&s)));
        let allowed = match who.kind {
            WhoKind::Private => name_in(&READ_CMDS) || name_in(&PRIVATE_EXTRA),
            WhoKind::Social => cmd_is("run"),
            WhoKind::Builder => name_in(&BUILDER_CMDS),
        };
        if !allowed {
            return Some(not_ok(&format!(
                "`watchers {}` isn't available here.",
                str_of(cmd)
            )));
        }
        if who.kind == WhoKind::Private && !name_in(&LIMITED_CMDS) && who.caller.limited {
            return Some(not_ok(&format!(
                "The owner limited this topic: `watchers {}` isn't available here (a watcher acts and reads with its own permissions).",
                str_of(cmd)
            )));
        }
        let Some(engine) = self.engines.get(&who.profile) else {
            return Some(not_ok("No watcher engine for this profile."));
        };
        let name_v = get(request, "name");
        let name: Option<String> = match name_v {
            Value::Null => None,
            Value::Str(p) if watch_spec::consts::NAME_RE.is_full_py(p).unwrap_or(false) => {
                Some(p.to_string_lossy().into_owned())
            }
            _ => return Some(not_ok("Bad watcher name.")),
        };
        if who.kind == WhoKind::Builder
            && ["show", "validate", "test", "propose"]
                .iter()
                .any(|c| cmd_is(c))
            && name != who.name
        {
            let own = who.name.clone().unwrap_or_default();
            return Some(not_ok(&format!(
                "The builder of {own} can only work on {own}."
            )));
        }
        match self
            .run(engine, &str_of(cmd), request, name.as_deref(), &who)
            .await
        {
            Ended::Text(t) => Some(req(vec![("ok", Value::Bool(true)), ("text", sv(&t))])),
            Ended::Invalid(m) => Some(not_ok(&format!("Invalid: {m}"))),
            Ended::Crash => None,
        }
    }

    #[allow(clippy::too_many_lines)] // one arm per command, as Python's `_run`
    async fn run(
        &self,
        e: &Arc<Engine>,
        cmd: &str,
        request: &Dict,
        name: Option<&str>,
        who: &Who,
    ) -> Ended {
        let shown = name.unwrap_or("None");
        match cmd {
            "help" => Ended::Text(HELP.to_owned()),
            "list" => Ended::Text(list_text(e).await),
            "lib" => Ended::Text(e.lib_catalog()),
            "show" => Ended::Text(show_text(e, name).await),
            "runs" => {
                let Ok(limit) = int_or(get(request, "limit"), 15) else {
                    return Ended::Crash;
                };
                let runs = match name {
                    Some(n) => match e.db.runs(&e.profile, n, limit) {
                        Ok(r) => r,
                        Err(_) => return Ended::Crash,
                    },
                    None => Vec::new(),
                };
                let lines: Vec<String> = runs
                    .iter()
                    .map(|r| {
                        let error = match &r.error {
                            Some(x) if !x.is_empty() => format!("\u{b7} {x}"),
                            _ => String::new(),
                        };
                        chars_head(
                            &format!(
                                "{} {} [{}]{} {} {}",
                                r.started,
                                r.id,
                                r.status,
                                if r.test.unwrap_or(0) != 0 {
                                    " (test)"
                                } else {
                                    ""
                                },
                                r.summary.clone().unwrap_or_default(),
                                error
                            ),
                            400,
                        )
                    })
                    .collect();
                Ended::Text(if lines.is_empty() {
                    "No runs yet.".to_owned()
                } else {
                    lines.join("\n")
                })
            }
            "logs" => {
                let run_id = if truthy(get(request, "run")) {
                    str_of(get(request, "run"))
                } else {
                    String::new()
                };
                let run = match e.db.run(&run_id) {
                    Ok(r) => r,
                    Err(_) => return Ended::Crash,
                };
                let Some(run) = run.filter(|r| r.profile == e.profile) else {
                    return Ended::Text("No such run.".to_owned());
                };
                match e.run_file(&run.name, &run_id).filter(truthy) {
                    Some(data) => {
                        let text = pyjson::dumps(
                            &data,
                            &DumpOptions {
                                ensure_ascii: false,
                                indent: Some(1),
                                ..DumpOptions::default()
                            },
                        )
                        .unwrap_or_default();
                        Ended::Text(chars_head(&text, 30000))
                    }
                    None => Ended::Text("The run file is gone.".to_owned()),
                }
            }
            "space" => {
                if name
                    .and_then(|n| e.watcher(n))
                    .is_some_and(|w| w.spec.social())
                {
                    return Ended::Text(
                        "The saved data of a watcher that reads Instagram/Threads isn't shown."
                            .to_owned(),
                    );
                }
                let got = e
                    .tools(
                        req(vec![
                            ("cmd", sv("watch.space_get")),
                            ("name", name.map_or(Value::Null, sv)),
                        ]),
                        300.0,
                    )
                    .await;
                if !truthy(get(&got, "ok")) {
                    return Ended::Text(format!("No space: {}", str_of(get(&got, "error"))));
                }
                let mut files: Vec<(String, Vec<u8>)> = Vec::new();
                if let Value::Dict(d) = get(&got, "files") {
                    for (p, data) in d {
                        let Ok(raw) = super::b64::decode_value(data) else {
                            return Ended::Crash;
                        };
                        files.push((p.to_string_lossy().into_owned(), raw));
                    }
                }
                files.sort_by(|a, b| a.0.chars().cmp(b.0.chars()).then_with(|| a.1.cmp(&b.1)));
                let out: Vec<String> = files
                    .iter()
                    .map(|(p, raw)| {
                        let cut = raw.get(..3000).unwrap_or(raw);
                        format!(
                            "## {p} ({} bytes)\n{}",
                            raw.len(),
                            String::from_utf8_lossy(cut)
                        )
                    })
                    .collect();
                Ended::Text(if out.is_empty() {
                    "The space is empty.".to_owned()
                } else {
                    out.join("\n\n")
                })
            }
            "audit" => {
                let Ok(limit) = int_or(get(request, "limit"), 20) else {
                    return Ended::Crash;
                };
                let got = e
                    .tools(
                        req(vec![
                            ("cmd", sv("watch.audit")),
                            ("name", name.map_or(Value::Null, sv)),
                            ("limit", Value::int(limit)),
                        ]),
                        300.0,
                    )
                    .await;
                let rows: Vec<Value> = if truthy(get(&got, "ok")) {
                    match get(&got, "items") {
                        Value::List(l) => l.clone(),
                        _ => Vec::new(),
                    }
                } else {
                    Vec::new()
                };
                let lines: Vec<String> = rows
                    .iter()
                    .map(|r| {
                        chars_head(
                            &pyjson::dumps(r, &DumpOptions::no_ascii()).unwrap_or_default(),
                            400,
                        )
                    })
                    .collect();
                Ended::Text(if lines.is_empty() {
                    "No actions recorded.".to_owned()
                } else {
                    lines.join("\n")
                })
            }
            "validate" => {
                let Some(n) = name else { return Ended::Crash };
                let files = match e.draft_files(n) {
                    Ok(f) => f,
                    Err(x) => return x.into(),
                };
                let spec = match watch_spec::parse(&files, Some(n)) {
                    Ok(s) => s,
                    Err(x) => return x.into(),
                };
                let entries = match watch_spec::manifest(&spec) {
                    Ok(v) => v,
                    Err(x) => return x.into(),
                };
                match watch_spec::describe(&spec, &entries) {
                    Ok(d) => Ended::Text(format!(
                        "Valid (version {}).\n{d}",
                        chars_head(&spec.hash, 12)
                    )),
                    Err(x) => x.into(),
                }
            }
            "test" => {
                let Some(n) = name else { return Ended::Crash };
                let Ok(items) = int_or(get(request, "items"), 3) else {
                    return Ended::Crash;
                };
                match e
                    .test(n, usize::try_from(items.clamp(1, 5)).unwrap_or(3))
                    .await
                {
                    Ok(t) => Ended::Text(t),
                    Err(x) => x.into(),
                }
            }
            "propose" => {
                let Some(n) = name else { return Ended::Crash };
                let here = matches!(get(request, "here"), Value::Bool(true));
                match e.propose(n, here).await {
                    Ok(t) => Ended::Text(t),
                    Err(x) => x.into(),
                }
            }
            "build" => {
                let text = if truthy(get(request, "text")) {
                    str_of(get(request, "text"))
                } else {
                    String::new()
                };
                let text = pytext::strs::strip(&text).to_owned();
                if text.is_empty() || text.chars().count() > 4000 {
                    return Ended::Text(
                        "Say what the watcher should do (up to 4000 characters).".to_owned(),
                    );
                }
                let Some(n) = name else { return Ended::Crash };
                Ended::Text(e.start_build(n, &text, &who.caller, truthy(get(request, "change"))))
            }
            "pause" => {
                let resp = e
                    .tools(
                        req(vec![
                            ("cmd", sv("watch.status")),
                            ("name", name.map_or(Value::Null, sv)),
                            ("status", sv("paused")),
                        ]),
                        300.0,
                    )
                    .await;
                e.mark_dirty();
                Ended::Text(if truthy(get(&resp, "ok")) {
                    format!("Paused {shown}.")
                } else {
                    format!("Couldn't pause: {}", str_of(get(&resp, "error")))
                })
            }
            "run" if who.kind == WhoKind::Social => {
                // A run reading strangers' posts could be talked into starting it over and over: once per 10 minutes,
                // never while a run is waiting, and quiet hours apply (owner=False).
                let Some(n) = name else { return Ended::Crash };
                // One guard over the check and the enqueue (Python has no await between them): two requests at
                // once cannot both pass the gap check. Nothing below awaits.
                let mut runs = lock(&self.social_runs);
                match e.db.busy_count(&e.profile, n) {
                    Ok(0) => {}
                    Ok(_) => {
                        return Ended::Text(format!(
                            "A run of {n} is already queued or running; its summary will come to the owner."
                        ));
                    }
                    Err(_) => return Ended::Crash,
                }
                let last = runs.get(&e.profile).copied();
                if last.is_some_and(|t| t.elapsed() < SOCIAL_RUN_GAP) {
                    return Ended::Text(format!(
                        "{n} was started from here less than 10 minutes ago; not again yet."
                    ));
                }
                let text = match e.manual(n, "Ampi in social mode", false) {
                    Ok(t) => t,
                    Err(_) => return Ended::Crash,
                };
                if text.starts_with("Queued ") {
                    // a refused start doesn't count
                    runs.insert(e.profile.clone(), Instant::now());
                }
                Ended::Text(text)
            }
            "run" => match e.manual(shown, "Ampi in chat", false) {
                Ok(t) => Ended::Text(t),
                Err(_) => Ended::Crash,
            },
            "retry" => {
                let id = if truthy(get(request, "run")) {
                    str_of(get(request, "run"))
                } else {
                    String::new()
                };
                match e.retry(&id) {
                    Ok(t) => Ended::Text(t),
                    Err(_) => Ended::Crash,
                }
            }
            _ => Ended::Text("Unknown command.".to_owned()),
        }
    }
}

/// `json.loads(line)` of the bytes `readline()` returned.
fn parse_line(raw: &[u8]) -> Option<Value> {
    let text = decode_json_bytes(raw).ok()?;
    let (mapped, had_surrogate) = to_mapped(&text);
    let mut v = pyjson::loads(&mapped).ok()?;
    if had_surrogate {
        unmap(&mut v);
    }
    Some(v)
}

/// `list_text(e)`: `/watchers` and `watchers list`.
pub async fn list_text(e: &Engine) -> String {
    let resp = e.tools(req(vec![("cmd", sv("watch.list"))]), 300.0).await;
    if !truthy(get(&resp, "ok")) {
        return format!("Can't list watchers: {}", str_of(get(&resp, "error")));
    }
    let mut infos: Vec<Dict> = match get(&resp, "watchers") {
        Value::List(l) => l
            .iter()
            .filter_map(|v| match v {
                Value::Dict(d) => Some(d.clone()),
                _ => None,
            })
            .collect(),
        _ => Vec::new(),
    };
    let name_of = |d: &Dict| {
        if has(d, "name") {
            str_of(get(d, "name"))
        } else {
            String::new()
        }
    };
    infos.sort_by_key(name_of);
    let mut rows: Vec<String> = Vec::new();
    for info in &infos {
        if matches!(get(info, "status"), Value::Str(p) if p.as_str() == Some("deleted")) {
            continue;
        }
        let name = if has(info, "name") {
            str_of(get(info, "name"))
        } else {
            "?".to_owned()
        };
        let w = e.watcher(&name);
        let today =
            e.db.today(&e.profile, &name)
                .unwrap_or(crate::watchdb::Today {
                    runs: 0,
                    llm: 0,
                    actions: 0,
                    failed: 0,
                });
        let when = w
            .as_ref()
            .map(|w| {
                w.spec
                    .triggers
                    .iter()
                    .map(|t| watch_spec::trigger_text(t).unwrap_or_default())
                    .collect::<Vec<_>>()
                    .join("; ")
            })
            .unwrap_or_default();
        let risk = if has(info, "risk") {
            str_of(get(info, "risk"))
        } else {
            String::new()
        };
        let icon = watch_spec::consts::risk_icon(&risk).unwrap_or("");
        let asks = if matches!(get(info, "mode"), Value::Str(p) if p.as_str() == Some("ask")) {
            " (asks each time)"
        } else {
            ""
        };
        let queued = e.db.queued_count(&e.profile, &name).unwrap_or(0);
        rows.push(format!(
            "{icon} {name} \u{2014} {}{asks} \u{b7} {when} \u{b7} today {} runs, {} failed, {queued} queued\n   {}",
            str_of(get(info, "status")),
            today.runs,
            today.failed,
            if has(info, "description") { str_of(get(info, "description")) } else { String::new() }
        ));
    }
    if rows.is_empty() {
        "No watchers yet.".to_owned()
    } else {
        rows.join("\n")
    }
}

/// `show_text(e, name)`: `/watcher NAME` and `watchers show`.
pub async fn show_text(e: &Engine, name: Option<&str>) -> String {
    let Some(name) = name.filter(|n| !n.is_empty()) else {
        return "Which watcher?".to_owned();
    };
    let resp = e.tools(req(vec![("cmd", sv("watch.list"))]), 300.0).await;
    let info: Option<Dict> = if truthy(get(&resp, "ok")) {
        match get(&resp, "watchers") {
            Value::List(l) => l.iter().find_map(|x| match x {
                Value::Dict(d) if matches!(get(d, "name"), Value::Str(p) if p.as_str() == Some(name)) => {
                    Some(d.clone())
                }
                _ => None,
            }),
            _ => None,
        }
    } else {
        None
    };
    let w = e.watcher(name);
    let mut lines = vec![name.to_owned()];
    if let Some(info) = &info {
        let or = |k: &str, d: &str| {
            if has(info, k) {
                str_of(get(info, k))
            } else {
                d.to_owned()
            }
        };
        lines.push(format!(
            "Status: {} \u{b7} mode: {} \u{b7} risk: {} \u{b7} version {}",
            str_of(get(info, "status")),
            str_of(get(info, "mode")),
            str_of(get(info, "risk")),
            chars_head(&or("hash", ""), 12)
        ));
        lines.push(format!("Request: {}", or("request", "")));
        lines.push(format!(
            "Created {}, approved {}",
            or("created", "?"),
            or("approved", "?")
        ));
    } else {
        lines.push("Not approved yet (or unknown).".to_owned());
    }
    if let Some(w) = &w
        && let Ok(entries) = watch_spec::manifest(&w.spec)
        && let Ok(text) = watch_spec::describe(&w.spec, &entries)
    {
        lines.push(text);
    }
    let today =
        e.db.today(&e.profile, name)
            .unwrap_or(crate::watchdb::Today {
                runs: 0,
                llm: 0,
                actions: 0,
                failed: 0,
            });
    lines.push(format!(
        "Today: {} runs, {} AI calls, {} actions, {} failed; {} queued",
        today.runs,
        today.llm,
        today.actions,
        today.failed,
        e.db.queued_count(&e.profile, name).unwrap_or(0)
    ));
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn int_or_follows_python_int_of_a_string() {
        let s = |t: &str| Value::Str(pyjson::PyStr::from(t));
        assert_eq!(int_or(&s("1_0"), 3), Ok(10));
        assert_eq!(int_or(&s(" -5 "), 3), Ok(-5));
        assert_eq!(int_or(&s("+7"), 3), Ok(7));
        assert_eq!(int_or(&s(""), 3), Ok(3));
        for bad in ["1__0", "_1", "1_", "1.5", "--1", "0x10", "1 0"] {
            assert_eq!(int_or(&s(bad), 3), Err(()), "{bad}");
        }
    }
}
