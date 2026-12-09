//! What `parse` and the functions after it do with TOML dates, times and datetimes (Python `date`, `time`,
//! `datetime` objects), huge integers, floats beyond f64 and deep nesting, against Python 3.12.3
//! (`tests/cases/toml_values.json`, written by `gen_python_toml_values.py`).
//!
//! A date is none of a table, list, text or number, so the type checks refuse it with Python's own words; it is
//! hashable; `json.dumps` of it is a `TypeError`. An integer is exact (below i64::MIN too, no stand-ins, no limit
//! on how many), a decimal one of more than 4300 digits is a `ValueError` out of `parse`, `0x`/`0o`/`0b` have no
//! limit; `1e1000` is `inf`; nesting fails where Python's `RecursionError` does.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use common::files_of;
use pyjson::{DumpError, DumpOptions, PyStr, Value, dumps, loads};
use watch_spec::py::{dict_of, get};
use watch_spec::{
    Error, describe, grant_list, manifest, parse, risk, trigger_identity, trigger_text,
};

fn text(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        other => panic!("not a string: {other:?}"),
    }
}

/// `Foreign` objects become their `repr` in angle brackets, as the generator's `default=` does.
fn lenient_text(v: &Value) -> Result<String, DumpError> {
    let mut v = v.clone();
    let mut stack = vec![&mut v];
    while let Some(v) = stack.pop() {
        match v {
            Value::Foreign(o) => *v = Value::str(&format!("<{}>", o.repr)),
            Value::List(items) => stack.extend(items.iter_mut()),
            Value::Dict(d) => stack.extend(d.values_mut()),
            _ => {}
        }
    }
    dumps(&v, &DumpOptions::default())
}

/// `(class, text)` of what Python raises for a failed `dumps`.
fn dump_error(e: &DumpError) -> (String, String) {
    let class = match e {
        DumpError::NotSerializable(_) => "TypeError",
        _ => "ValueError",
    };
    (class.to_owned(), e.to_string())
}

fn outcome(name: &str, r: Result<Value, Error>, want: &[Value]) -> Option<String> {
    let want_kind = text(&want[1]);
    let (kind, a, b) = match r {
        Ok(v) => match lenient_text(&v) {
            Ok(t) => ("ok".to_owned(), t, String::new()),
            Err(e) => {
                let (c, m) = dump_error(&e);
                ("err".to_owned(), c, m)
            }
        },
        Err(e) => (
            "err".to_owned(),
            e.error_type().unwrap_or("SpecError").to_owned(),
            e.message().to_owned(),
        ),
    };
    let same = kind == want_kind
        && if kind == "ok" {
            a == text(&want[2])
        } else {
            a == text(&want[2]) && b == text(&want[3])
        };
    (!same).then(|| format!("{name}: want {want:?}, got {kind} {a} {b}"))
}

fn strict(v: &Value) -> Result<Value, Error> {
    match dumps(v, &DumpOptions::default()) {
        Ok(t) => Ok(Value::str(&t)),
        Err(e) => {
            let (c, m) = dump_error(&e);
            Err(Error::crash(
                if c == "TypeError" {
                    "TypeError"
                } else {
                    "ValueError"
                },
                m,
            ))
        }
    }
}

fn run_case(c: &pyjson::Dict) -> Vec<String> {
    let note = text(get(c, "note"));
    let toml = text(get(c, "toml"));
    let mut files = std::collections::BTreeMap::new();
    files.insert("watcher.toml".to_owned(), toml.clone().into_bytes());
    if toml.contains("\"lib/m\"") {
        files.insert("lib/m.py".to_owned(), b"print()".to_vec());
    }
    if toml.contains("\"prompts/p.md\"") {
        files.insert("prompts/p.md".to_owned(), b"Do it.".to_vec());
    }
    let files = files_of(&{
        let mut d = pyjson::Dict::new();
        for (k, v) in &files {
            d.insert(
                PyStr::from(k.as_str()),
                Value::str(&String::from_utf8_lossy(v)),
            );
        }
        Value::Dict(d)
    });
    let Value::List(parse_want) = get(c, "parse") else {
        panic!()
    };
    let Value::List(steps_want) = get(c, "steps") else {
        // a parse that fails
        let got = parse(&files, None);
        return match got {
            Ok(_) => vec![format!("{note}: want {parse_want:?}, parsed")],
            Err(e) => {
                let ok = e.error_type().unwrap_or("SpecError") == text(&parse_want[1])
                    && e.message() == text(&parse_want[2]);
                if ok {
                    Vec::new()
                } else {
                    vec![format!(
                        "{note}: want {parse_want:?}, got {}: {}",
                        e.error_type().unwrap_or("SpecError"),
                        e.message()
                    )]
                }
            }
        };
    };
    let spec = match parse(&files, None) {
        Ok(s) => s,
        Err(e) => return vec![format!("{note}: want a spec, got {}", e.message())],
    };
    let limits = Value::Dict(
        spec.limits
            .pairs()
            .into_iter()
            .map(|(k, v)| (PyStr::from(k), Value::int(v)))
            .collect(),
    );
    let triggers = Value::List(spec.triggers.clone());
    let steps = Value::List(spec.steps.clone());
    let entries = manifest(&spec);
    let mut bad = Vec::new();
    for want in steps_want {
        let Value::List(want) = want else { panic!() };
        let name = text(&want[0]);
        if text(&want[1]) == "toodeep" {
            continue;
        }
        let got: Result<Value, Error> = match name.as_str() {
            "triggers" => Ok(triggers.clone()),
            "steps" => Ok(steps.clone()),
            "limits" => Ok(limits.clone()),
            "dumps_steps" => strict(&steps),
            "dumps_triggers" => strict(&triggers),
            "manifest" => entries.clone().map(Value::List),
            "risk" => entries.clone().and_then(|e| {
                risk(&e).map(|(level, reasons)| {
                    Value::List(vec![
                        Value::str(level),
                        Value::List(reasons.iter().map(|r| Value::str(r)).collect()),
                    ])
                })
            }),
            "grant_list" => entries
                .clone()
                .and_then(|e| grant_list(&e))
                .map(Value::List),
            "describe" => entries
                .clone()
                .and_then(|e| describe(&spec, &e))
                .map(|t| Value::str(&t)),
            n if n.starts_with("identity:") => {
                let i: usize = n[9..].parse().unwrap();
                trigger_identity(&spec.triggers[i]).map(|t| Value::str(&t))
            }
            n if n.starts_with("trigger_text:") => {
                let i: usize = n[13..].parse().unwrap();
                trigger_text(&spec.triggers[i]).map(|t| Value::str(&t))
            }
            other => panic!("step {other}"),
        };
        // `dumps_*` print a text, which Python's lenient dump quotes again: compare the text of the value
        if let Some(b) = outcome(&format!("{note} / {name}"), got, want) {
            bad.push(b);
        }
    }
    bad
}

#[test]
fn toml_values_behave_like_python_objects() {
    let path =
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/cases/toml_values.json");
    let doc = loads(&std::fs::read_to_string(path).unwrap()).unwrap();
    let Value::List(cases) = get(dict_of(&doc).unwrap(), "cases") else {
        panic!()
    };
    // a thread with the 2 MB stack of any Rust thread: nothing here may need more
    let cases: Vec<Value> = cases.clone();
    let failures = std::thread::Builder::new()
        .stack_size(2 * 1024 * 1024)
        .spawn(move || {
            let mut bad = Vec::new();
            for c in &cases {
                bad.extend(run_case(dict_of(c).unwrap()));
            }
            (cases.len(), bad)
        })
        .unwrap()
        .join()
        .unwrap();
    eprintln!(
        "toml_values: {} cases, {} differ",
        failures.0,
        failures.1.len()
    );
    assert!(
        failures.1.is_empty(),
        "{} differences:\n{}",
        failures.1.len(),
        failures
            .1
            .iter()
            .take(20)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
}
