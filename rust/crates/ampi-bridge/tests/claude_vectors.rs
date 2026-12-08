//! Every case of `tests/vectors/claude_*.json` (recorded from Python 3.12.3's own `claude_runner.py` and `bot.py`)
//! through the Rust runner and its helpers. `claude_mcp_setup.json` is the permission broker's.
//!
//! The one case that cannot run: `claude_run_turn.json` "a lone surrogate in the prompt" (Python's
//! `UnicodeEncodeError` after the spawn, the child left running). A Rust `&str` holds no lone surrogate; the test
//! checks the case is that one and says so. `claude_thread_id.json`'s surrogate case is checked through
//! `watcher_thread_id_py`, which refuses it as Python's `encode` does.
#![allow(
    clippy::unwrap_used,
    clippy::expect_used,
    clippy::indexing_slicing,
    clippy::too_many_lines
)]

use std::collections::{BTreeMap, VecDeque};
use std::ffi::OsString;
use std::io;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use ampi_bridge::claude_setup::{
    COMMAND_RUNNERS, EDIT_TOOLS, SOCIAL_COMMANDS, SOCIAL_DENIED, SOCIAL_ORIGIN, is_browse_rule,
    social_setup, watcher_thread_id_py, watcher_tools, without_browse,
};
use ampi_bridge::registry::Tag;
use ampi_bridge::runner::{
    BILLING_ENV_VARS, BoxFuture, BuildArgs, CancelToken, DENIED_TOOLS, EDIT_TOOLS_SCOPED, Env,
    Exit, HookError, MISSING_SESSION_PATTERN, Process, RunError, RunHooks, RunResult, Runner,
    SESSION_IN_USE_PATTERN, SpawnSpec, Spawner, Topic, Turn, WATCHERS_DENY, WORKSPACE_EDIT,
    build_args, clean_env, parse_output_value, scope_tools,
};
use pyjson::{Dict, PyStr, Value};
use tokio::sync::Notify;
use watch_spec::py;

fn load(name: &str) -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/vectors")
        .join(name);
    pyjson::loads(&std::fs::read_to_string(p).unwrap()).unwrap()
}

fn dict(v: &Value) -> &Dict {
    match v {
        Value::Dict(d) => d,
        other => panic!("not an object: {other:?}"),
    }
}

fn get<'a>(d: &'a Dict, k: &str) -> Option<&'a Value> {
    d.get(&PyStr::from(k))
}

fn cases(file: &str) -> Vec<(String, Value, Value)> {
    let doc = load(file);
    let list = match get(dict(&doc), "cases").unwrap() {
        Value::List(l) => l.clone(),
        other => panic!("{other:?}"),
    };
    list.iter()
        .map(|c| {
            let d = dict(c);
            let input = get(d, "input").unwrap().clone();
            let note = get(dict(&input), "note").map(text).unwrap_or_default();
            (
                note,
                input,
                get(d, "output").cloned().unwrap_or(Value::Null),
            )
        })
        .collect()
}

fn text(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        other => panic!("not a string: {other:?}"),
    }
}

fn opt_text(v: Option<&Value>) -> Option<String> {
    match v {
        None | Some(Value::Null) => None,
        Some(v) => Some(text(v)),
    }
}

fn texts(v: Option<&Value>) -> Vec<String> {
    match v {
        None | Some(Value::Null) => vec![],
        Some(Value::List(l)) => l.iter().map(text).collect(),
        Some(other) => panic!("not a list: {other:?}"),
    }
}

fn flag(v: Option<&Value>) -> bool {
    matches!(v, Some(Value::Bool(true)))
}

fn s(x: &str) -> Value {
    Value::str(x)
}

fn list_of(items: &[String]) -> Value {
    Value::List(items.iter().map(|x| s(x)).collect())
}

fn strs_eq(a: &[&str], b: &[String]) {
    assert_eq!(a.iter().map(|x| (*x).to_owned()).collect::<Vec<_>>(), b);
}

// --- argv, scope_tools, clean_env, parse_output ------------------------------------------------------------------

#[test]
fn argv_vectors() {
    let all = cases("claude_argv.json");
    assert!(all.len() >= 38);
    for (note, input, output) in &all {
        let d = dict(input);
        let command = texts(get(d, "command"));
        let allowed = texts(get(d, "allowed_tools"));
        let extra_args = texts(get(d, "extra_args"));
        let extra_denied = texts(get(d, "extra_denied"));
        let session = text(get(d, "session_id").unwrap());
        let (model, append) = (
            opt_text(get(d, "model")),
            opt_text(get(d, "append_system_prompt")),
        );
        let (settings, tools) = (opt_text(get(d, "settings_file")), opt_text(get(d, "tools")));
        let (system, schema) = (
            opt_text(get(d, "system_prompt")),
            opt_text(get(d, "json_schema")),
        );
        let sources = opt_text(get(d, "setting_sources"));
        let got = build_args(&BuildArgs {
            command: &command,
            session_id: &session,
            resume: flag(get(d, "resume")),
            model: model.as_deref(),
            allowed_tools: &allowed,
            append_system_prompt: append.as_deref(),
            extra_args: &extra_args,
            settings_file: settings.as_deref(),
            tools: tools.as_deref(),
            system_prompt: system.as_deref(),
            json_schema: schema.as_deref(),
            watchers_edit: flag(get(d, "watchers_edit")),
            extra_denied: &extra_denied,
            setting_sources: sources.as_deref(),
        });
        assert_eq!(got, texts(get(dict(output), "argv")), "{note}");
    }
}

#[test]
fn scope_tools_vectors() {
    let all = cases("claude_scope_tools.json");
    assert!(all.len() >= 36);
    for (note, input, output) in &all {
        let allowed = texts(get(dict(input), "allowed"));
        assert_eq!(
            scope_tools(&allowed),
            texts(get(dict(output), "scoped")),
            "{note} {allowed:?}"
        );
    }
}

fn os_env(v: &Value) -> Vec<(OsString, OsString)> {
    dict(v)
        .iter()
        .map(|(k, v)| {
            (
                OsString::from(k.to_string_lossy().into_owned()),
                OsString::from(text(v)),
            )
        })
        .collect()
}

#[test]
fn clean_env_vectors() {
    let all = cases("claude_clean_env.json");
    assert!(all.len() >= 16);
    for (note, input, output) in &all {
        let d = dict(input);
        let secrets = texts(get(d, "secret_names"));
        let got = clean_env(os_env(get(d, "environ").unwrap()), &secrets);
        let want: Env = os_env(get(dict(output), "env").unwrap())
            .into_iter()
            .collect();
        assert_eq!(got, want, "{note}");
    }
}

fn parsed_value(p: &ampi_bridge::runner::Parsed) -> Value {
    let mut d = Dict::new();
    for (k, v) in [
        ("ok", Value::Bool(p.ok)),
        ("text", p.text.clone()),
        ("error", p.error.as_deref().map_or(Value::Null, s)),
        ("cost_usd", p.cost_usd.clone()),
        ("duration_ms", p.duration_ms.clone()),
        ("timed_out", Value::Bool(false)),
        ("cancelled", Value::Bool(false)),
    ] {
        d.insert(PyStr::from(k), v);
    }
    Value::Dict(d)
}

#[test]
fn parse_output_vectors() {
    let all = cases("claude_parse_output.json");
    assert!(all.len() >= 38);
    for (note, input, output) in &all {
        let d = dict(input);
        let rc = match get(d, "returncode").unwrap() {
            Value::Int(n) => i32::try_from(n.to_i64().unwrap()).unwrap(),
            other => panic!("{other:?}"),
        };
        let got = parsed_value(&parse_output_value(
            rc,
            &text(get(d, "stdout").unwrap()),
            &text(get(d, "stderr").unwrap()),
        ));
        assert_eq!(&got, output, "{note}");
    }
}

// --- run_turn against a fake child ---------------------------------------------------------------------------------

#[derive(Clone, Default)]
struct Events(Arc<Mutex<Vec<Value>>>);

impl Events {
    fn push(&self, v: Value) {
        self.0.lock().unwrap().push(v);
    }
}

fn b64(s: &str) -> Vec<u8> {
    use base64::Engine;
    base64::engine::general_purpose::STANDARD.decode(s).unwrap()
}

struct FakeSpec {
    behavior: String,
    returncode: i32,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    stubborn: bool,
    terminate_raises: bool,
}

struct FakeSpawner {
    procs: Mutex<VecDeque<FakeSpec>>,
    events: Events,
    cancel: CancelToken,
}

impl Spawner for FakeSpawner {
    fn spawn(&self, spec: &SpawnSpec) -> io::Result<Box<dyn Process>> {
        let next = self
            .procs
            .lock()
            .unwrap()
            .pop_front()
            .expect("a child for this spawn");
        if next.behavior == "spawn_fails" {
            return Err(io::ErrorKind::NotFound.into());
        }
        let env = spec
            .env
            .iter()
            .map(|(k, v)| (PyStr::from(k.to_str().unwrap()), s(v.to_str().unwrap())))
            .collect::<Dict>();
        self.events.push(Value::List(vec![
            s("spawn"),
            py::obj(vec![
                ("argv", list_of(&spec.argv)),
                ("cwd", s(spec.cwd.to_str().unwrap())),
                ("env", Value::Dict(env)),
                ("pipes", Value::Bool(true)),
            ]),
        ]));
        Ok(Box::new(Fake {
            spec: next,
            events: self.events.clone(),
            cancel: self.cancel.clone(),
            killed: Arc::new(AtomicBool::new(false)),
            wake: Arc::new(Notify::new()),
        }))
    }
}

struct Fake {
    spec: FakeSpec,
    events: Events,
    cancel: CancelToken,
    killed: Arc<AtomicBool>,
    wake: Arc<Notify>,
}

impl Process for Fake {
    fn pid(&self) -> u32 {
        4242
    }

    fn communicate<'a>(&'a mut self, input: &'a [u8]) -> BoxFuture<'a, io::Result<Exit>> {
        Box::pin(async move {
            match self.spec.behavior.as_str() {
                "exit" => {
                    self.events.push(Value::List(vec![
                        s("stdin"),
                        s(std::str::from_utf8(input).unwrap()),
                    ]));
                    Ok(Exit {
                        code: self.spec.returncode,
                        stdout: self.spec.stdout.clone(),
                        stderr: self.spec.stderr.clone(),
                    })
                }
                other => {
                    if other == "cancel" {
                        self.cancel.cancel();
                    }
                    std::future::pending().await
                }
            }
        })
    }

    fn try_wait(&mut self) -> io::Result<Option<i32>> {
        Ok(None)
    }

    fn terminate(&mut self) -> io::Result<bool> {
        self.events.push(Value::List(vec![s("terminate")]));
        Ok(!self.spec.terminate_raises)
    }

    fn kill(&mut self) {
        self.events.push(Value::List(vec![s("kill")]));
        self.killed.store(true, Ordering::SeqCst);
        self.wake.notify_one();
    }

    fn wait(&mut self) -> BoxFuture<'_, ()> {
        Box::pin(async move {
            while self.spec.stubborn && !self.killed.load(Ordering::SeqCst) {
                self.wake.notified().await;
            }
        })
    }
}

struct FakeHooks {
    on_spawn: Option<String>,
    on_exit: Option<String>,
    events: Events,
}

impl RunHooks for FakeHooks {
    fn on_spawn<'a>(
        &'a self,
        pid: u32,
        origin: &'a str,
        tag: &'a Tag,
        topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>> {
        Box::pin(async move {
            let Some(mode) = &self.on_spawn else {
                return Ok(());
            };
            let mut ev = vec![
                s("on_spawn"),
                Value::int(i64::from(pid)),
                s(origin),
                tag_value(tag),
            ];
            if let Some(t) = topic {
                ev.push(Value::List(vec![
                    s(&t.scope),
                    Value::Bool(t.restricted),
                    Value::Bool(t.limited),
                ]));
            }
            self.events.push(Value::List(ev));
            match mode.as_str() {
                "ok" => Ok(()),
                "error" => Err(HookError::Failed("RuntimeError".into())),
                "not_registered" => Err(HookError::NotRegistered),
                other => panic!("{other}"),
            }
        })
    }

    fn on_exit(&self, pid: u32) -> BoxFuture<'_, Result<(), HookError>> {
        Box::pin(async move {
            let Some(mode) = &self.on_exit else {
                return Ok(());
            };
            self.events
                .push(Value::List(vec![s("on_exit"), Value::int(i64::from(pid))]));
            match mode.as_str() {
                "ok" => Ok(()),
                _ => Err(HookError::Failed("RuntimeError".into())),
            }
        })
    }
}

fn tag_value(tag: &Tag) -> Value {
    match tag {
        Tag::None | Tag::Other => Value::Null,
        Tag::Chat {
            profile,
            chat_id,
            thread_id,
            words,
        } => Value::List(vec![
            s("chat"),
            s(profile),
            Value::int(*chat_id),
            Value::int(*thread_id),
            s(words),
        ]),
        Tag::Builder { profile, name } => Value::List(vec![s("builder"), s(profile), s(name)]),
        Tag::Social { profile } => Value::List(vec![s("social"), s(profile)]),
    }
}

fn tag_of(v: Option<&Value>) -> Tag {
    let Some(Value::List(l)) = v else {
        return Tag::None;
    };
    let kind = text(&l[0]);
    let int = |v: &Value| match v {
        Value::Int(n) => n.to_i64().unwrap(),
        other => panic!("{other:?}"),
    };
    match (kind.as_str(), l.len()) {
        ("chat", 5) => Tag::Chat {
            profile: text(&l[1]),
            chat_id: int(&l[2]),
            thread_id: int(&l[3]),
            words: text(&l[4]),
        },
        ("builder", 3) => Tag::Builder {
            profile: text(&l[1]),
            name: text(&l[2]),
        },
        ("social", 2) => Tag::Social {
            profile: text(&l[1]),
        },
        _ => Tag::Other,
    }
}

fn result_value(r: &RunResult) -> Value {
    py::obj(vec![
        ("ok", Value::Bool(r.ok)),
        ("text", s(&r.text)),
        ("error", r.error.as_deref().map_or(Value::Null, s)),
        ("cost_usd", r.cost_usd.map_or(Value::Null, Value::Float)),
        ("duration_ms", r.duration_ms.map_or(Value::Null, Value::int)),
        ("timed_out", Value::Bool(r.timed_out)),
        ("cancelled", Value::Bool(r.cancelled)),
    ])
}

fn fake_spec(p: &Value) -> FakeSpec {
    let d = dict(p);
    let bytes = |plain: &str, enc: &str| {
        get(d, enc).map_or_else(
            || {
                get(d, plain)
                    .map(|v| text(v).into_bytes())
                    .unwrap_or_default()
            },
            |v| b64(&text(v)),
        )
    };
    FakeSpec {
        behavior: opt_text(get(d, "behavior")).unwrap_or_else(|| "exit".into()),
        returncode: match get(d, "returncode") {
            Some(Value::Int(n)) => i32::try_from(n.to_i64().unwrap()).unwrap(),
            _ => 0,
        },
        stdout: bytes("stdout", "stdout_b64"),
        stderr: bytes("stderr", "stderr_b64"),
        stubborn: flag(get(d, "stubborn")),
        terminate_raises: flag(get(d, "terminate_raises")),
    }
}

#[tokio::test(start_paused = true)]
async fn run_turn_vectors() {
    let all = cases("claude_run_turn.json");
    assert!(all.len() >= 44);
    let mut skipped = 0;
    for (note, input, output) in &all {
        let d = dict(input);
        let prompt = match get(d, "prompt").unwrap() {
            Value::Str(p) => match p.as_str() {
                Some(p) => p.to_owned(),
                None => {
                    // Python: UnicodeEncodeError after the spawn, the child left running. Not representable.
                    assert!(note.contains("lone surrogate"), "{note}");
                    skipped += 1;
                    continue;
                }
            },
            other => panic!("{other:?}"),
        };
        let events = Events::default();
        let cancel = CancelToken::new();
        let spawner = FakeSpawner {
            procs: Mutex::new(match get(d, "procs").unwrap() {
                Value::List(l) => l.iter().map(fake_spec).collect(),
                other => panic!("{other:?}"),
            }),
            events: events.clone(),
            cancel: cancel.clone(),
        };
        let env: Env = match get(d, "env").unwrap() {
            Value::Null => clean_env(os_env(get(d, "os_environ").unwrap()), &[] as &[&str]),
            v => os_env(v).into_iter().collect(),
        };
        let command = texts(get(d, "command"));
        let timeout = match get(d, "timeout_seconds").unwrap() {
            Value::Int(n) => n.to_f64().unwrap(),
            Value::Float(f) => *f,
            other => panic!("{other:?}"),
        };
        let settings = opt_text(get(d, "settings_file"));
        let mut runner = Runner::new(&command, timeout, 4, Some(env), settings.as_deref())
            .with_spawner(Arc::new(spawner));
        let (hs, he) = (opt_text(get(d, "on_spawn")), opt_text(get(d, "on_exit")));
        if hs.is_some() || he.is_some() {
            runner = runner.with_hooks(Arc::new(FakeHooks {
                on_spawn: hs,
                on_exit: he,
                events: events.clone(),
            }));
        }
        let mut turn = Turn::new(
            &prompt,
            text(get(d, "cwd").unwrap()),
            &text(get(d, "session_id").unwrap()),
        );
        turn.started = flag(get(d, "started"));
        turn.model = opt_text(get(d, "model"));
        turn.allowed_tools = texts(get(d, "allowed_tools"));
        turn.append_system_prompt = opt_text(get(d, "append_system_prompt"));
        turn.extra_args = texts(get(d, "extra_args"));
        turn.origin = opt_text(get(d, "origin"));
        turn.extra_env = match get(d, "extra_env") {
            Some(v) => dict(v)
                .iter()
                .map(|(k, v)| (k.to_string_lossy().into_owned(), text(v)))
                .collect(),
            None => BTreeMap::new(),
        };
        turn.tag = tag_of(get(d, "tag"));
        turn.tools = opt_text(get(d, "tools"));
        turn.system_prompt = opt_text(get(d, "system_prompt"));
        turn.json_schema = opt_text(get(d, "json_schema"));
        turn.watchers_edit = flag(get(d, "watchers_edit"));
        turn.extra_denied = texts(get(d, "extra_denied"));
        turn.setting_sources = opt_text(get(d, "setting_sources"));
        turn.topic = match get(d, "topic") {
            Some(Value::List(l)) => Some(Topic {
                scope: text(&l[0]),
                restricted: flag(l.get(1)),
                limited: flag(l.get(2)),
            }),
            _ => None,
        };

        let got = runner.run_turn(&turn, &cancel).await;
        let want = dict(output);
        match (got, get(want, "raised")) {
            (Ok(r), None) => assert_eq!(&result_value(&r), get(want, "result").unwrap(), "{note}"),
            (Err(RunError::Cancelled), Some(v)) => assert_eq!(text(v), "CancelledError", "{note}"),
            (Err(RunError::Spawn(e)), Some(v)) => {
                assert_eq!(
                    (text(v), e.kind()),
                    ("FileNotFoundError".to_owned(), io::ErrorKind::NotFound),
                    "{note}"
                );
            }
            (other, raised) => panic!("{note}: {other:?} vs {raised:?}"),
        }
        let got_events = Value::List(events.0.lock().unwrap().clone());
        assert_eq!(&got_events, get(want, "events").unwrap(), "{note}");
    }
    assert_eq!(skipped, 1);
}

// --- the bot's helpers ---------------------------------------------------------------------------------------------

#[test]
fn browse_rule_vectors() {
    let doc = load("claude_browse_rule.json");
    strs_eq(&COMMAND_RUNNERS, &texts(get(dict(&doc), "command_runners")));
    let all = cases("claude_browse_rule.json");
    assert_eq!(all.len(), 171);
    for (note, input, output) in &all {
        let rule = text(get(dict(input), "rule").unwrap());
        let want = flag(get(dict(output), "is_browse_rule"));
        assert_eq!(is_browse_rule(&rule), want, "{note} {rule:?}");
    }
}

#[test]
fn without_browse_vectors() {
    let all = cases("claude_without_browse.json");
    assert!(all.len() >= 11);
    for (note, input, output) in &all {
        let tools = texts(get(dict(input), "tools"));
        assert_eq!(
            without_browse(&tools),
            texts(get(dict(output), "tools")),
            "{note}"
        );
    }
}

#[test]
fn watcher_tools_vectors() {
    let all = cases("claude_watcher_tools.json");
    assert!(all.len() >= 15);
    for (note, input, output) in &all {
        let d = dict(input);
        let profile = texts(get(d, "profile"));
        let own = match get(d, "watcher") {
            Some(Value::List(_)) => Some(texts(get(d, "watcher"))),
            _ => None,
        };
        assert_eq!(
            watcher_tools(own.as_deref(), &profile),
            texts(get(dict(output), "tools")),
            "{note}"
        );
    }
}

#[test]
fn thread_id_vectors() {
    let doc = load("claude_thread_id.json");
    let list = match get(dict(&doc), "cases").unwrap() {
        Value::List(l) => l,
        other => panic!("{other:?}"),
    };
    assert!(list.len() >= 30);
    for c in list {
        let d = dict(c);
        let name = match get(dict(get(d, "input").unwrap()), "name").unwrap() {
            Value::Str(n) => n.clone(),
            other => panic!("{other:?}"),
        };
        match get(d, "output") {
            Some(out) => {
                let want = match get(dict(out), "id").unwrap() {
                    Value::Int(n) => n.to_i64().unwrap(),
                    other => panic!("{other:?}"),
                };
                assert_eq!(watcher_thread_id_py(&name), Ok(want), "{name:?}");
                assert!((-1_000_000_000..0).contains(&want));
            }
            None => {
                assert_eq!(text(get(d, "error_type").unwrap()), "UnicodeEncodeError");
                assert!(watcher_thread_id_py(&name).is_err());
            }
        }
    }
}

#[test]
fn social_vectors() {
    let doc = load("claude_social.json");
    strs_eq(&SOCIAL_DENIED, &texts(get(dict(&doc), "social_denied")));
    assert_eq!(
        text(get(dict(&doc), "social_origin").unwrap()),
        SOCIAL_ORIGIN
    );
    let commands: BTreeMap<String, String> = dict(get(dict(&doc), "social_commands").unwrap())
        .iter()
        .map(|(k, v)| (k.to_string_lossy().into_owned(), text(v)))
        .collect();
    assert_eq!(
        commands,
        SOCIAL_COMMANDS
            .iter()
            .map(|(a, b)| ((*a).to_owned(), (*b).to_owned()))
            .collect()
    );
    let all = cases("claude_social.json");
    assert_eq!(all.len(), 17);
    for (note, input, output) in &all {
        let d = dict(input);
        let tools = texts(get(d, "tools"));
        let environ: BTreeMap<String, String> = dict(get(d, "environ").unwrap())
            .iter()
            .map(|(k, v)| (k.to_string_lossy().into_owned(), text(v)))
            .collect();
        let got = social_setup(
            &tools,
            "<python>",
            &["-I", "-m", "assistant_bridge.social_mcp"],
            |k| environ.get(k).cloned(),
        );
        let want = dict(output);
        assert_eq!(got.allowed, texts(get(want, "allowed")), "{note}");
        assert_eq!(got.extra_args, texts(get(want, "extra_args")), "{note}");
        let run_env: BTreeMap<String, String> = dict(get(want, "run_env").unwrap())
            .iter()
            .map(|(k, v)| (k.to_string_lossy().into_owned(), text(v)))
            .collect();
        assert_eq!(got.env, run_env, "{note}");
        assert_eq!(text(get(want, "origin").unwrap()), SOCIAL_ORIGIN);
        // the whole argv a social run gets
        let command = vec!["claude".to_owned()];
        let denied: Vec<String> = SOCIAL_DENIED.iter().map(|x| (*x).to_owned()).collect();
        let argv = build_args(&BuildArgs {
            command: &command,
            session_id: "11111111-2222-3333-4444-555555555555",
            resume: false,
            model: Some("sonnet"),
            allowed_tools: &got.allowed,
            append_system_prompt: Some("S"),
            extra_args: &got.extra_args,
            settings_file: Some("/etc/claude-assistant/claude-settings.json"),
            tools: Some(""),
            system_prompt: None,
            json_schema: None,
            watchers_edit: false,
            extra_denied: &denied,
            setting_sources: Some(""),
        });
        assert_eq!(argv, texts(get(want, "argv")), "{note}");
    }
}

#[test]
fn constants_vector() {
    let all = cases("claude_constants.json");
    assert_eq!(all.len(), 1);
    let c = dict(&all[0].2);
    strs_eq(&BILLING_ENV_VARS, &texts(get(c, "BILLING_ENV_VARS")));
    strs_eq(&DENIED_TOOLS, &texts(get(c, "DENIED_TOOLS")));
    assert_eq!(text(get(c, "WATCHERS_DENY").unwrap()), WATCHERS_DENY);
    assert_eq!(text(get(c, "WORKSPACE_EDIT").unwrap()), WORKSPACE_EDIT);
    strs_eq(&EDIT_TOOLS_SCOPED, &texts(get(c, "EDIT_TOOLS_SCOPED")));
    strs_eq(&EDIT_TOOLS, &texts(get(c, "EDIT_TOOLS")));
    strs_eq(&SOCIAL_DENIED, &texts(get(c, "SOCIAL_DENIED")));
    assert_eq!(text(get(c, "SOCIAL_ORIGIN").unwrap()), SOCIAL_ORIGIN);
    strs_eq(&COMMAND_RUNNERS, &texts(get(c, "COMMAND_RUNNERS")));
    for (key, pattern) in [
        ("MISSING_SESSION_PATTERN", MISSING_SESSION_PATTERN),
        ("SESSION_IN_USE_PATTERN", SESSION_IN_USE_PATTERN),
    ] {
        let Some(Value::List(l)) = get(c, key) else {
            panic!("{key}")
        };
        assert_eq!(
            (text(&l[0]), flag(l.get(1))),
            (pattern.to_owned(), true),
            "{key}"
        );
    }
    assert_eq!(
        get(c, "STOP_TERM_WAIT_SECONDS"),
        Some(&Value::int(
            ampi_bridge::runner::STOP_TERM_WAIT.as_secs() as i64
        ))
    );
    // INSTALL_TIMEOUT is permissions.py's: the broker's
}
