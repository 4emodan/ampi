//! Retry rules, the constant tables and the permissions mirror against the stored Python results.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use std::collections::BTreeSet;

use common::{Tally, load, show};
use pyjson::{PyStr, Value};
use watch_spec::Result;
use watch_spec::consts::{
    self, AGENT_CHANGING_TOOLS, AGENT_FORBIDDEN_BASH, AGENT_TOOL_RE, CHECKOUT_LIMIT_KEYS,
    COND_FORMS, DAYS, ENUM_RE, FIELD_RE, HIDDEN_RE, LIMITS, LIST_RE, MAX_FILE, MAX_FILES,
    MAX_SNAPSHOT, MAX_STEPS, MODEL_ID_RE, MODELS, NAME_RE, PATH_RE, PROPOSE_FORBIDDEN_BASH, REF_RE,
    SENDS_OUT, SNAPSHOT_DIRS, SOCIAL_PREFIXES, SOCIAL_SESSION_READS, STEP_ID_RE, STEP_TYPES,
    TEST_STUB_OPS, TIME_RE, TRIGGERS, WHOLE_REF_RE, WRITE_OPS,
};
use watch_spec::permissions::{MAX_ROLE, OUTSIDE_TOOLS, topic_scope, watcher_scope};
use watch_spec::py::{dict_of, get, obj, str_list};
use watch_spec::retry::{
    FAILS_BEFORE_FAILING, REFUSED, RETRY_DELAYS, Retry, TRANSIENT, failure, kept_error,
    retry_decision,
};

fn text(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        _ => panic!("not text"),
    }
}

fn texts(v: &Value) -> Option<String> {
    match v {
        Value::Null => None,
        other => Some(text(other)),
    }
}

fn strs(items: &[&str]) -> Value {
    str_list(items.iter().copied())
}

fn constants() -> Value {
    obj(vec![
        (
            "RETRY_DELAYS",
            Value::List(
                RETRY_DELAYS
                    .iter()
                    .map(|n| Value::int(i64::from(*n)))
                    .collect(),
            ),
        ),
        (
            "FAILS_BEFORE_FAILING",
            Value::int(i64::from(FAILS_BEFORE_FAILING)),
        ),
        ("TRANSIENT", Value::str(TRANSIENT.source())),
        (
            "TRANSIENT_flags",
            Value::int(i64::from(TRANSIENT.flag_bits())),
        ),
        ("REFUSED", Value::str(REFUSED.source())),
        ("REFUSED_flags", Value::int(i64::from(REFUSED.flag_bits()))),
    ])
}

fn retry_case(d: &pyjson::Dict) -> Result<Value> {
    let error = texts(get(d, "error"));
    Ok(match &*text(get(d, "fn")) {
        "failure" => {
            let f = failure(&text(get(d, "error")))?;
            obj(vec![
                ("step", Value::str(&f.step)),
                ("transient", Value::Bool(f.transient)),
            ])
        }
        "transient" => Value::Bool(TRANSIENT.is_search(&text(get(d, "error")))?),
        "refused" => Value::Bool(REFUSED.is_search(&text(get(d, "error")))?),
        "kept_error" => {
            let social = matches!(get(d, "social"), Value::Bool(true));
            kept_error(social, error.as_deref())?.map_or(Value::Null, |s| Value::str(&s))
        }
        "retry" => {
            let attempts = match get(d, "attempts") {
                Value::Int(n) => u32::try_from(n.to_u64().unwrap()).unwrap(),
                _ => 0,
            };
            let Value::Int(actions) = get(d, "actions") else {
                panic!("actions")
            };
            let actions = i64::try_from(actions.to_u64().unwrap()).unwrap();
            let has_row = matches!(get(d, "has_row"), Value::Bool(true));
            match retry_decision(
                &text(get(d, "status")),
                has_row,
                actions,
                error.as_deref(),
                attempts,
            )? {
                Retry::After(s) => obj(vec![
                    ("retry", Value::Bool(true)),
                    ("delay_seconds", Value::int(i64::from(s))),
                ]),
                Retry::Exhausted => obj(vec![
                    ("retry", Value::Bool(false)),
                    ("reason", Value::str("attempts exhausted")),
                ]),
                Retry::NotEligible => obj(vec![
                    ("retry", Value::Bool(false)),
                    ("reason", Value::str("not eligible")),
                ]),
            }
        }
        "constants" => constants(),
        other => panic!("unknown fn {other}"),
    })
}

#[test]
fn retry_vectors() {
    let v = load("watch_spec_retry");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_retry");
    for c in &cases {
        t.record(c, retry_case(dict_of(c.input).unwrap()));
    }
    t.finish(cases.len());
}

fn permissions_case(d: &pyjson::Dict) -> Result<Value> {
    Ok(match &*text(get(d, "fn")) {
        "constants" => obj(vec![
            (
                "OUTSIDE_TOOLS",
                Value::Dict(
                    OUTSIDE_TOOLS
                        .iter()
                        .map(|(k, tools)| (PyStr::from(*k), strs(tools)))
                        .collect(),
                ),
            ),
            ("MAX_ROLE", Value::int(MAX_ROLE)),
        ]),
        "watcher_scope" => Value::str(&watcher_scope(
            &text(get(d, "profile")),
            &text(get(d, "name")),
        )),
        "topic_scope" => {
            let Value::Int(n) = get(d, "thread") else {
                panic!("thread")
            };
            let thread = n.to_i64().expect("a thread inside 64 bits");
            Value::str(&topic_scope(
                &text(get(d, "profile")),
                &text(get(d, "place")),
                thread,
            ))
        }
        other => panic!("unknown fn {other}"),
    })
}

#[test]
fn permissions_vectors() {
    let v = load("watch_spec_permissions");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_permissions");
    for c in &cases {
        t.record(c, permissions_case(dict_of(c.input).unwrap()));
    }
    t.finish(cases.len());
}

fn sorted(items: impl IntoIterator<Item = &'static str>) -> Value {
    let set: BTreeSet<&str> = items.into_iter().collect();
    str_list(set)
}

fn tables() -> Value {
    let int = |n: i64| Value::int(n);
    let usize_value = |n: usize| Value::int(i64::try_from(n).unwrap());
    let triggers = Value::Dict(
        TRIGGERS
            .iter()
            .map(|t| {
                (
                    PyStr::from(t.name),
                    obj(vec![
                        ("source", t.source.map_or(Value::Null, Value::str)),
                        (
                            "every",
                            t.every
                                .map_or(Value::Null, |(a, b)| Value::List(vec![int(a), int(b)])),
                        ),
                    ]),
                )
            })
            .collect(),
    );
    let write_ops = Value::Dict(
        WRITE_OPS
            .iter()
            .map(|(name, info)| {
                (
                    PyStr::from(*name),
                    obj(vec![
                        ("level", Value::str(info.level.as_str())),
                        ("route", strs(info.route)),
                        ("subject", strs(info.subject)),
                    ]),
                )
            })
            .collect(),
    );
    let mut not_for: BTreeSet<&str> = consts::NOT_FOR_WATCHERS_OWN.iter().copied().collect();
    not_for.extend(SOCIAL_SESSION_READS.iter().copied());
    not_for.extend(consts::social_session_writes());
    obj(vec![
        ("NAME_RE", Value::str(NAME_RE.source())),
        ("STEP_ID_RE", Value::str(STEP_ID_RE.source())),
        ("PATH_RE", Value::str(PATH_RE.source())),
        ("TIME_RE", Value::str(TIME_RE.source())),
        ("MODEL_ID_RE", Value::str(MODEL_ID_RE.source())),
        ("FIELD_RE", Value::str(FIELD_RE.source())),
        ("LIST_RE", Value::str(LIST_RE.source())),
        ("ENUM_RE", Value::str(ENUM_RE.source())),
        ("REF_RE", Value::str(REF_RE.source())),
        ("WHOLE_REF_RE", Value::str(WHOLE_REF_RE.source())),
        ("HIDDEN_RE", Value::str(HIDDEN_RE.source())),
        ("AGENT_TOOL_RE", Value::str(AGENT_TOOL_RE.source())),
        (
            "AGENT_CHANGING_TOOLS",
            Value::str(AGENT_CHANGING_TOOLS.source()),
        ),
        ("DAYS", strs(&DAYS)),
        ("MAX_FILE", usize_value(MAX_FILE)),
        ("MAX_SNAPSHOT", usize_value(MAX_SNAPSHOT)),
        ("MAX_FILES", usize_value(MAX_FILES)),
        ("MAX_STEPS", usize_value(MAX_STEPS)),
        ("SNAPSHOT_DIRS", strs(&SNAPSHOT_DIRS)),
        ("MODELS", strs(&MODELS)),
        ("STEP_TYPES", strs(&STEP_TYPES)),
        ("COND_FORMS", strs(&COND_FORMS)),
        ("TRIGGERS", triggers),
        (
            "LIMIT_DEFAULTS",
            Value::Dict(
                LIMITS
                    .iter()
                    .map(|(k, d, _)| (PyStr::from(*k), int(*d)))
                    .collect(),
            ),
        ),
        (
            "LIMIT_RANGES",
            Value::Dict(
                LIMITS
                    .iter()
                    .map(|(k, _, (lo, hi))| {
                        (
                            PyStr::from(*k),
                            Value::List(vec![int(*lo as i64), int(*hi as i64)]),
                        )
                    })
                    .collect(),
            ),
        ),
        ("CHECKOUT_LIMIT_KEYS", strs(&CHECKOUT_LIMIT_KEYS)),
        ("WRITE_OPS", write_ops),
        ("NOT_FOR_WATCHERS", str_list(not_for)),
        (
            "SOCIAL_SESSION_READS",
            sorted(SOCIAL_SESSION_READS.iter().copied()),
        ),
        ("SOCIAL_PREFIXES", strs(&SOCIAL_PREFIXES)),
        (
            "SOCIAL_SESSION_WRITES",
            sorted(consts::social_session_writes()),
        ),
        ("TEST_STUB_OPS", sorted(TEST_STUB_OPS.iter().copied())),
        ("SENDS_OUT", sorted(SENDS_OUT.iter().copied())),
        (
            "AGENT_FORBIDDEN_BASH",
            sorted(AGENT_FORBIDDEN_BASH.iter().copied()),
        ),
        (
            "PROPOSE_FORBIDDEN_BASH",
            sorted(PROPOSE_FORBIDDEN_BASH.iter().copied()),
        ),
        (
            "OUTSIDE_TOOLS",
            Value::Dict(
                OUTSIDE_TOOLS
                    .iter()
                    .map(|(k, tools)| (PyStr::from(*k), strs(tools)))
                    .collect(),
            ),
        ),
        (
            "RISK_ICON",
            Value::Dict(
                ["low", "medium", "high"]
                    .into_iter()
                    .map(|k| (PyStr::from(k), Value::str(consts::risk_icon(k).unwrap())))
                    .collect(),
            ),
        ),
    ])
}

#[test]
fn tables_match_python() {
    let v = load("watch_spec_tables");
    let cases = v.cases();
    assert_eq!(cases.len(), 1);
    let want = cases[0].output.unwrap();
    let got = tables();
    // Compare key by key, so a failure names the table.
    let (want_d, got_d) = (dict_of(want).unwrap(), dict_of(&got).unwrap());
    let want_keys: Vec<String> = want_d
        .keys()
        .map(|k| k.to_string_lossy().into_owned())
        .collect();
    let got_keys: Vec<String> = got_d
        .keys()
        .map(|k| k.to_string_lossy().into_owned())
        .collect();
    assert_eq!(
        want_keys, got_keys,
        "the tables of Python and Rust differ in their names"
    );
    for (k, w) in want_d {
        assert_eq!(
            show(w),
            show(get(got_d, &k.to_string_lossy())),
            "table {k} differs"
        );
    }
}
