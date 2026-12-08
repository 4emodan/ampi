//! Every case of `tests/vectors/watch_{triggers,time,poll,pipeline,failure}.json` (recorded from Python 3.12.3's own
//! `triggers.py`, `pipeline.py` and `engine.py` by `tests/vectors/gen_watch_engine_vectors.py`) through the Rust port
//! in `ampi_bridge::watch`.
//!
//! The comparison is `json.dumps` text of the result against the recorded output (the same text catches key order
//! and the difference between `1` and `1.0`); an error is compared by class name and `str(exception)`. No case is
//! skipped: a case that cannot be matched is listed in [`KNOWN_DIFFERENCES`] with its reason, is still run, and the
//! test prints it.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::collections::{HashMap, VecDeque};
use std::path::Path;
use std::sync::Mutex;

use ampi_bridge::watch::failure as fail;
use ampi_bridge::watch::helpers as pipe;
use ampi_bridge::watch::pydt::Dt;
use ampi_bridge::watch::triggers as trig;
use ampi_bridge::watch::{Ask, AskTg, BoxFuture, Browse, PyError};
use pyjson::{Dict, DumpOptions, PyStr, Value, dumps, loads};
use sha2::{Digest, Sha256};
use watch_spec::py::{dict_of, get, has, obj, text, truthy};

/// Cases that Python and the port answer differently, by id, with the reason.
///
/// Both are an `ignore` pattern with a backreference, run under `re.I`: Python compares the lower-cased characters of
/// the group and of the backreference, which `pytext::PyRegex` does not translate (it refuses the pattern as
/// `Unsupported`; `pytext::pyre::KNOWN_DIFFERENCES`, "backreference-ignore-case"). `watch_spec::pat::compile_check`
/// refuses such a pattern when the watcher is approved, so one never reaches the engine; the port answers
/// `UnsupportedPattern` for it instead of a result.
const KNOWN_DIFFERENCES: &[(&str, &str)] = &[
    (
        "trig-lines-069",
        "numbered backreference under re.I is not translated by pytext (refused at approval by compile_check)",
    ),
    (
        "trig-lines-070",
        "named backreference (?P=x) under re.I is not translated by pytext (refused at approval by compile_check)",
    ),
];

fn vectors(name: &str) -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/vectors")
        .join(format!("{name}.json"));
    let raw = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{}: {e}", path.display()));
    let doc = loads(&raw).unwrap_or_else(|e| panic!("{name}: {e}"));
    match get(dict_of(&doc).unwrap(), "cases") {
        Value::List(cases) => cases.clone(),
        _ => panic!("{name}: no cases"),
    }
}

/// `{"$ids": [prefix, n]}`, `{"$fill": [text, n]}` and `{"$float": ...}` expanded (inputs and outputs).
fn expand(v: &Value) -> Value {
    match v {
        Value::Dict(d) => {
            if d.len() == 1 {
                let (k, x) = d.iter().next().unwrap();
                match (k.as_str(), x) {
                    (Some("$ids"), Value::List(a)) => {
                        let (Value::Str(prefix), Value::Int(n)) = (&a[0], &a[1]) else {
                            panic!("bad $ids")
                        };
                        let n: usize = n.to_string().parse().unwrap();
                        return Value::List(
                            (0..n)
                                .map(|i| text(format!("{}{i}", prefix.to_string_lossy())))
                                .collect(),
                        );
                    }
                    (Some("$fill"), Value::List(a)) => {
                        let (Value::Str(t), Value::Int(n)) = (&a[0], &a[1]) else {
                            panic!("bad $fill")
                        };
                        let n: usize = n.to_string().parse().unwrap();
                        let mut out = PyStr::new();
                        for _ in 0..n {
                            out.push_py(t);
                        }
                        return Value::Str(out);
                    }
                    (Some("$float"), Value::Str(f)) => {
                        return Value::Float(match f.as_str().unwrap() {
                            "nan" => f64::NAN,
                            "inf" => f64::INFINITY,
                            "-inf" => f64::NEG_INFINITY,
                            other => panic!("bad $float {other}"),
                        });
                    }
                    _ => {}
                }
            }
            let mut out = Dict::new();
            for (k, x) in d {
                out.insert(k.clone(), expand(x));
            }
            Value::Dict(out)
        }
        Value::List(l) => Value::List(l.iter().map(expand).collect()),
        other => other.clone(),
    }
}

fn show(v: &Value) -> String {
    dumps(v, &DumpOptions::default()).unwrap_or_else(|e| format!("<{e}>"))
}

fn s(v: &Value) -> String {
    match v {
        Value::Str(p) => p.to_string_lossy().into_owned(),
        other => panic!("not a str: {other:?}"),
    }
}

fn int(n: i64) -> Value {
    Value::int(n)
}

fn pystr_value(p: PyStr) -> Value {
    Value::Str(p)
}

fn list(items: Vec<Value>) -> Value {
    Value::List(items)
}

fn input_get<'a>(input: &'a Value, k: &str) -> &'a Value {
    get(dict_of(input).unwrap(), k)
}

fn input_has(input: &Value, k: &str) -> bool {
    has(dict_of(input).unwrap(), k)
}

fn input_str(input: &Value, k: &str) -> PyStr {
    match input_get(input, k) {
        Value::Str(p) => p.clone(),
        other => panic!("{k}: not a str: {other:?}"),
    }
}

/// `state` of an input: `None` for a missing key or JSON `null` (the cases always pass a state; `null` is `None`).
fn state_of(input: &Value) -> Option<&Value> {
    match input_get(input, "state") {
        Value::Null => None,
        other => Some(other),
    }
}

type Outcome = Result<Value, PyError>;

/// One file's cases against `run`: returns (cases run, cases that matched, failures).
fn check_file(name: &str, run: impl Fn(&Value) -> Outcome) -> (usize, usize, Vec<String>) {
    let known: HashMap<&str, &str> = KNOWN_DIFFERENCES.iter().copied().collect();
    let cases = vectors(name);
    let (mut matched, mut failures) = (0, Vec::new());
    for c in &cases {
        let d = dict_of(c).unwrap();
        let id = s(get(d, "id"));
        let input = expand(get(d, "input"));
        let got = run(&input);
        let ok = if has(d, "error") {
            match &got {
                Err(e) => {
                    e.message == s(get(d, "error")) && e.error_type == s(get(d, "error_type"))
                }
                Ok(_) => false,
            }
        } else {
            match &got {
                Ok(v) => show(v) == show(&expand(get(d, "output"))),
                Err(_) => false,
            }
        };
        if ok {
            matched += 1;
        } else if known.contains_key(id.as_str()) {
            println!("KNOWN DIFFERENCE {id}: {}", known[id.as_str()]);
        } else {
            let want = if has(d, "error") {
                format!("{}: {}", s(get(d, "error_type")), s(get(d, "error")))
            } else {
                show(&expand(get(d, "output")))
            };
            let have = match &got {
                Ok(v) => show(v),
                Err(e) => format!("{}: {}", e.error_type, e.message),
            };
            let clip = |t: String| t.chars().take(1500).collect::<String>();
            failures.push(format!(
                "{id} ({})\n  input: {}\n  want:  {}\n  have:  {}",
                s(get(d, "why")),
                clip(show(&input)),
                clip(want),
                clip(have)
            ));
        }
    }
    (cases.len(), matched, failures)
}

fn report(name: &str, (total, matched, failures): (usize, usize, Vec<String>)) {
    println!(
        "{name}: {total} cases, {matched} pass, {} known differences, {} failures",
        total - matched - failures.len(),
        failures.len()
    );
    assert!(
        failures.is_empty(),
        "{name}: {} of {total} cases fail:\n{}",
        failures.len(),
        failures
            .iter()
            .take(25)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
}

// ---------------------------------------------------------------------------------------------- watch_triggers

fn constants_triggers() -> Value {
    let engine = obj(vec![
        ("TRANSIENT_PATTERN", text(fail::TRANSIENT.source())),
        (
            "TRANSIENT_FLAGS",
            int(i64::from(fail::TRANSIENT.flag_bits())),
        ),
        ("REFUSED_PATTERN", text(fail::REFUSED.source())),
        ("REFUSED_FLAGS", int(i64::from(fail::REFUSED.flag_bits()))),
        (
            "RETRY_DELAYS",
            list(
                fail::RETRY_DELAYS
                    .iter()
                    .map(|d| int(i64::from(*d)))
                    .collect(),
            ),
        ),
        (
            "FAILS_BEFORE_FAILING",
            int(i64::from(fail::FAILS_BEFORE_FAILING)),
        ),
        (
            "TRIGGER_FAILS_BEFORE_NOTICE",
            int(i64::from(fail::TRIGGER_FAILS_BEFORE_NOTICE)),
        ),
        ("SOCIAL_FAILS", int(i64::from(fail::SOCIAL_FAILS))),
        ("SYNC_EVERY", int(i64::from(fail::SYNC_EVERY))),
        ("PARKED_EVERY", int(i64::from(fail::PARKED_EVERY))),
        ("RUNS_KEEP_DAYS", int(i64::from(fail::RUNS_KEEP_DAYS))),
        ("BUILDS_PER_DAY", int(i64::from(fail::BUILDS_PER_DAY))),
        ("TESTS_PER_DAY", int(i64::from(fail::TESTS_PER_DAY))),
    ]);
    obj(vec![
        (
            "triggers",
            obj(vec![
                ("SEEN_MAX", int(trig::SEEN_MAX as i64)),
                ("MAX_ITEMS", int(trig::MAX_ITEMS as i64)),
                ("GMAIL_PER_POLL", int(trig::GMAIL_PER_POLL as i64)),
                ("REGEX_TIMEOUT", int(trig::REGEX_TIMEOUT as i64)),
                (
                    "LATE_LIMIT_SECONDS",
                    Value::Float((trig::LATE_LIMIT_US / 1_000_000) as f64),
                ),
                ("WEB_TEXT_MAX", int(trig::WEB_TEXT_MAX as i64)),
            ]),
        ),
        (
            "pipeline",
            obj(vec![
                ("IO_MAX", int(pipe::IO_MAX as i64)),
                ("SANDBOX_SOCKET", text(pipe::SANDBOX_SOCKET)),
                ("APPROVAL_TTL", int(pipe::APPROVAL_TTL)),
                ("DOT_PATTERN", text(pipe::DOT_PATTERN)),
                ("DOT_FLAGS", int(i64::from(pipe::DOT_FLAGS))),
            ]),
        ),
        ("engine", engine),
        (
            "days",
            list(watch_spec::consts::DAYS.iter().map(|d| text(*d)).collect()),
        ),
    ])
}

fn strs(v: &Value) -> Vec<PyStr> {
    match v {
        Value::List(l) => l
            .iter()
            .map(|x| match x {
                Value::Str(p) => p.clone(),
                other => panic!("not a str: {other:?}"),
            })
            .collect(),
        other => panic!("not a list: {other:?}"),
    }
}

fn run_triggers(input: &Value) -> Outcome {
    match s(input_get(input, "fn")).as_str() {
        "constants" => Ok(constants_triggers()),
        "_fresh" => {
            let ids = strs(input_get(input, "ids"));
            let cap = if input_has(input, "cap") {
                match input_get(input, "cap") {
                    Value::Int(n) => n.to_string().parse().unwrap(),
                    _ => panic!("cap"),
                }
            } else {
                trig::MAX_ITEMS
            };
            let (new, mem) = trig::fresh(&ids, state_of(input), cap)?;
            let new = list(new.into_iter().map(Value::Str).collect());
            if truthy(input_get(input, "digest")) {
                let Value::Dict(m) = &mem else { panic!("mem") };
                let seen = strs(get(m, "seen"));
                let mut rest = Dict::new();
                for (k, x) in m {
                    if k.as_str() != Some("seen") {
                        rest.insert(k.clone(), x.clone());
                    }
                }
                let joined = seen
                    .iter()
                    .map(|p| p.to_string_lossy().into_owned())
                    .collect::<Vec<_>>()
                    .join("\n");
                let digest: String = Sha256::digest(joined.as_bytes())
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect();
                let head = |items: &[Value]| list(items.iter().take(3).cloned().collect());
                let tail = |items: &[Value]| list(items[items.len().saturating_sub(3)..].to_vec());
                let seen_v: Vec<Value> = seen.iter().cloned().map(Value::Str).collect();
                let mut m2 = rest;
                m2.insert(
                    PyStr::from("seen"),
                    obj(vec![
                        ("len", int(seen.len() as i64)),
                        ("head", head(&seen_v)),
                        ("tail", tail(&seen_v)),
                        ("sha256", text(digest)),
                    ]),
                );
                let Value::List(n) = &new else { panic!() };
                let shaped = obj(vec![
                    ("len", int(n.len() as i64)),
                    ("head", head(n)),
                    ("tail", tail(n)),
                ]);
                return Ok(list(vec![shaped, Value::Dict(m2)]));
            }
            Ok(list(vec![new, mem]))
        }
        "_filter_lines" => {
            let lines = trig::filter_lines(&input_str(input, "text"), input_get(input, "ignore"))?;
            Ok(list(lines.into_iter().map(Value::Str).collect()))
        }
        "describe_item" => Ok(text(trig::describe_item(input_get(input, "item")))),
        other => panic!("fn {other}"),
    }
}

#[test]
fn watch_triggers() {
    report("watch_triggers", check_file("watch_triggers", run_triggers));
}

// ------------------------------------------------------------------------------------------------ watch_time

fn run_time(input: &Value) -> Outcome {
    let state = state_of(input);
    match s(input_get(input, "fn")).as_str() {
        "_every" => {
            let now = Dt::from_isoformat(&s(input_get(input, "now")))?;
            let (items, mem) = trig::every(input_get(input, "trigger"), state, &now)?;
            Ok(list(vec![list(items), mem]))
        }
        "_at" => {
            let now = Dt::from_isoformat(&s(input_get(input, "now")))?;
            let tz = s(input_get(input, "tz"));
            let (items, mem) = trig::at(input_get(input, "trigger"), state, &now, &tz)?;
            Ok(list(vec![list(items), mem]))
        }
        "zone" => {
            let name = s(input_get(input, "name"));
            let tz = ampi_bridge::zone::zone(&name).map_err(trig::zone_error)?;
            let at = Dt::from_isoformat(&s(input_get(input, "at")))?;
            let ts = jiff::Timestamp::from_microsecond(at.instant_us().unwrap()).unwrap();
            let info = tz.to_offset_info(ts);
            let off = i64::from(info.offset().seconds());
            let local = Dt {
                wall: ampi_bridge::watch::pydt::Naive::from_unix_us(
                    ts.as_microsecond() + off * 1_000_000,
                )?,
                offset_us: Some(off * 1_000_000),
            };
            Ok(obj(vec![
                (
                    "class",
                    text(if name == "UTC" {
                        "timezone"
                    } else {
                        "ZoneInfo"
                    }),
                ),
                ("isoformat", text(local.isoformat())),
                ("offset_seconds", Value::Float(off as f64)),
                ("tzname", text(info.abbreviation())),
            ]))
        }
        other => panic!("fn {other}"),
    }
}

#[test]
fn watch_time() {
    report("watch_time", check_file("watch_time", run_time));
}

// ------------------------------------------------------------------------------------------------ watch_poll

/// The scripted answers of one asker, in order, and the requests it saw.
struct Script {
    replies: Mutex<VecDeque<Value>>,
    calls: Mutex<Vec<Value>>,
    name: &'static str,
}

impl Script {
    fn new(name: &'static str, replies: &Value) -> Self {
        Self {
            replies: Mutex::new(match replies {
                Value::List(l) => l.iter().cloned().collect(),
                _ => VecDeque::new(),
            }),
            calls: Mutex::new(Vec::new()),
            name,
        }
    }

    fn reply(&self, request: Value) -> Result<Value, PyError> {
        self.calls.lock().unwrap().push(request);
        let Some(r) = self.replies.lock().unwrap().pop_front() else {
            return Err(PyError::new(
                "AssertionError",
                format!("unscripted {} call", self.name),
            ));
        };
        if let Value::Dict(d) = &r
            && let Some(Value::Dict(e)) = d.get(&PyStr::from("$raise"))
        {
            return Err(PyError::new(s(get(e, "type")), s(get(e, "text"))));
        }
        Ok(r)
    }

    fn unused(&self) -> usize {
        self.replies.lock().unwrap().len()
    }

    fn seen(&self) -> Value {
        list(self.calls.lock().unwrap().clone())
    }
}

struct AskScript(Script);
struct AskTgScript(Script);
struct BrowseScript(Script);

impl Ask for AskScript {
    fn ask(&self, request: Value) -> BoxFuture<'_, Result<Value, PyError>> {
        Box::pin(async move { self.0.reply(request) })
    }
}

impl AskTg for AskTgScript {
    fn ask_tg(&self, request: Value) -> BoxFuture<'_, Result<Value, PyError>> {
        Box::pin(async move { self.0.reply(request) })
    }
}

impl Browse for BrowseScript {
    fn browse(&self, url: Value) -> BoxFuture<'_, Result<Value, PyError>> {
        Box::pin(async move { self.0.reply(url) })
    }
}

fn run_poll(input: &Value) -> Outcome {
    let script = input_get(input, "script");
    let sd = dict_of(script).unwrap();
    let ask = AskScript(Script::new("ask", get(sd, "ask")));
    let ask_tg = AskTgScript(Script::new("ask_tg", get(sd, "ask_tg")));
    let browse = BrowseScript(Script::new("browse", get(sd, "browse")));
    let clock = Dt::from_isoformat(&s(input_get(input, "clock"))).unwrap();
    let tz = if input_has(input, "tz") {
        s(input_get(input, "tz"))
    } else {
        "Europe/Nicosia".to_owned()
    };
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let result = rt.block_on(trig::poll(
        input_get(input, "trigger"),
        state_of(input),
        &ask,
        &ask_tg,
        &browse,
        &tz,
        &clock,
    ));
    let mut out = Dict::new();
    let mut put = |k: &str, v: Value| {
        out.insert(PyStr::from(k), v);
    };
    match result {
        Ok((items, mem)) => put("result", obj(vec![("items", list(items)), ("state", mem)])),
        Err(e) => {
            put("error", text(e.message));
            put("error_type", text(e.error_type));
        }
    }
    put(
        "calls",
        obj(vec![
            ("ask", ask.0.seen()),
            ("ask_tg", ask_tg.0.seen()),
            ("browse", browse.0.seen()),
        ]),
    );
    let unused: Vec<(&str, usize)> = [
        ("ask", ask.0.unused()),
        ("ask_tg", ask_tg.0.unused()),
        ("browse", browse.0.unused()),
    ]
    .into_iter()
    .filter(|(_, n)| *n > 0)
    .collect();
    if !unused.is_empty() {
        put(
            "unused_replies",
            obj(unused
                .into_iter()
                .map(|(k, n)| (k, int(n as i64)))
                .collect()),
        );
    }
    // The case is compared as an output (a poll that raised is an output with `error`): see `watch_poll` below.
    Ok(Value::Dict(out))
}

#[test]
fn watch_poll() {
    // poll's own error is part of the output here, so the file's `output` carries `error`, not the case.
    report("watch_poll", check_file("watch_poll", run_poll));
}

// -------------------------------------------------------------------------------------------- watch_pipeline

fn run_pipeline(input: &Value) -> Outcome {
    match s(input_get(input, "fn")).as_str() {
        "constants" => Ok(obj(vec![
            ("IO_MAX", int(pipe::IO_MAX as i64)),
            ("STRUCTURED_SYSTEM", text(pipe::STRUCTURED_SYSTEM)),
            ("AGENT_SYSTEM", text(pipe::AGENT_SYSTEM)),
            ("DOT_PATTERN", text(pipe::DOT_PATTERN)),
            ("DOT_FLAGS", int(i64::from(pipe::DOT_FLAGS))),
        ])),
        "_clip" => Ok(pystr_value(pipe::clip(input_get(input, "value"))?)),
        "untrusted" => Ok(pystr_value(pipe::untrusted_with(
            &s(input_get(input, "token")),
            input_get(input, "text"),
        ))),
        "_json_from_text" => {
            let t = s(input_get(input, "text"));
            pipe::json_from_text(&t).map_err(|e| PyError::new(e.class_name(), e.message()))
        }
        "json_schema_for" => {
            let checked = pipe::check_schema(input_get(input, "schema"), "schema")?;
            Ok(pipe::json_schema_for(&checked)?)
        }
        "check_schema" => Ok(pipe::check_schema(input_get(input, "schema"), "schema")?),
        "_unlink" => Ok(pystr_value(pipe::unlink(&input_str(input, "text"))?)),
        "_defang" => {
            let social = input_has(input, "social") && truthy(input_get(input, "social"));
            pipe::defang(input_get(input, "value"), social)
        }
        "structured_system" => Ok(pystr_value(pipe::structured_system(
            &input_str(input, "fields"),
            &input_str(input, "task"),
        ))),
        "structured_system_for_schema" => {
            let checked = pipe::check_schema(input_get(input, "schema"), "schema")?;
            let fields = pipe::schema_prompt(&checked)?;
            Ok(pystr_value(pipe::structured_system(
                &fields,
                &input_str(input, "task"),
            )))
        }
        "agent_system" => Ok(pystr_value(pipe::agent_system(
            &input_str(input, "name"),
            &input_str(input, "task"),
        ))),
        other => panic!("fn {other}"),
    }
}

#[test]
fn watch_pipeline() {
    report("watch_pipeline", check_file("watch_pipeline", run_pipeline));
}

// ---------------------------------------------------------------------------------------------- watch_failure

fn run_failure(input: &Value) -> Outcome {
    match s(input_get(input, "fn")).as_str() {
        "constants" => Ok(get(dict_of(&constants_triggers()).unwrap(), "engine").clone()),
        "_failure" => {
            let f = fail::failure(input_get(input, "error"))?;
            Ok(obj(vec![
                ("step", text(f.step)),
                ("transient", Value::Bool(f.transient)),
            ]))
        }
        "_kept_error" => fail::kept_error(
            truthy(input_get(input, "social")),
            input_get(input, "error"),
        ),
        fn_name @ ("TRANSIENT" | "REFUSED") => {
            let rx = if fn_name == "TRANSIENT" {
                &fail::TRANSIENT
            } else {
                &fail::REFUSED
            };
            let t = s(input_get(input, "text"));
            let m = rx.search(&t)?;
            Ok(match m {
                Some(m) => obj(vec![
                    ("match", Value::Bool(true)),
                    (
                        "span",
                        list(vec![int(m.span().0 as i64), int(m.span().1 as i64)]),
                    ),
                    ("group", text(m.as_str())),
                ]),
                None => obj(vec![
                    ("match", Value::Bool(false)),
                    ("span", Value::Null),
                    ("group", Value::Null),
                ]),
            })
        }
        "retry_rule" => {
            let Value::Int(n) = input_get(input, "actions") else {
                panic!("actions")
            };
            Ok(Value::Bool(fail::should_retry(
                n.to_string().parse().unwrap(),
                input_get(input, "error"),
            )?))
        }
        other => panic!("fn {other}"),
    }
}

#[test]
fn watch_failure() {
    report("watch_failure", check_file("watch_failure", run_failure));
}
