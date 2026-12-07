//! `parse` against the stored Python results: the 15-family file, the older `spec_starter` file, and the
//! manifest family (manifest, risk, grants, describe, trigger text).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use common::{Tally, entries_of, files_b64, files_of, load, spec_result};
use pyjson::Value;
use watch_spec::check::check_snapshot_entries;
use watch_spec::py::{dict_of, get, has, obj, str_list};
use watch_spec::{Error, Result, Spec, describe, grant_list, manifest, parse, risk, trigger_text};

fn parse_input(input: &Value, b64: bool) -> Result<Spec> {
    let d = dict_of(input).unwrap();
    if !b64 {
        // A value that is not bytes (or files that are not a dict) cannot be a `Files`; `parse` starts with
        // `check_snapshot`, which refuses exactly those.
        let entries = entries_of(get(d, "files"));
        if dict_of(get(d, "files")).is_none() || entries.iter().any(|(_, data)| data.is_none()) {
            let view: Vec<(&str, Option<&[u8]>)> = entries
                .iter()
                .map(|(p, data)| (p.as_str(), data.as_deref()))
                .collect();
            check_snapshot_entries(&view)?;
            panic!("check_snapshot accepted a value that is not bytes");
        }
    }
    let files = if b64 {
        files_b64(get(d, "files"))
    } else {
        files_of(get(d, "files"))
    };
    let expected = match get(d, "expected_name") {
        Value::Str(s) => Some(s.to_string_lossy().into_owned()),
        _ => None,
    };
    parse(&files, expected.as_deref())
}

#[test]
fn parse_vectors() {
    let v = load("watch_spec_parse");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_parse");
    for c in &cases {
        t.record(c, parse_input(c.input, false).and_then(|s| spec_result(&s)));
    }
    t.finish(cases.len());
}

#[test]
fn spec_starter() {
    let v = load("spec_starter");
    let cases = v.cases();
    let mut t = Tally::new("spec_starter");
    for c in &cases {
        let got = match parse_input(c.input, true) {
            Err(e) if e.is_refusal() => Ok(obj(vec![
                ("ok", Value::Bool(false)),
                ("error", Value::str(e.message())),
            ])),
            Err(e) => Err(e),
            Ok(spec) => (|| {
                let entries = manifest(&spec)?;
                let (level, reasons) = risk(&entries)?;
                let mut ids = Vec::new();
                for t in &spec.triggers {
                    ids.push(Value::str(&watch_spec::trigger_identity(t)?));
                }
                let limits = Value::Dict(
                    spec.limits
                        .pairs()
                        .into_iter()
                        .map(|(k, n)| (pyjson::PyStr::from(k), Value::int(n)))
                        .collect(),
                );
                Ok(obj(vec![
                    ("ok", Value::Bool(true)),
                    ("name", Value::str(&spec.name)),
                    ("description", Value::str(&spec.description)),
                    ("triggers", Value::List(spec.triggers.clone())),
                    ("steps", Value::List(spec.steps.clone())),
                    ("limits", limits),
                    ("uses", str_list(spec.uses.iter().map(String::as_str))),
                    ("hash", Value::str(&spec.hash)),
                    ("manifest", Value::List(entries)),
                    (
                        "risk",
                        Value::List(vec![
                            Value::str(level),
                            str_list(reasons.iter().map(String::as_str)),
                        ]),
                    ),
                    ("trigger_identities", Value::List(ids)),
                ]))
            })(),
        };
        // A refused document is `{ok: false, error}` here; the TOML wording is compared like in the other file.
        let want_ok = get(dict_of(c.output.unwrap()).unwrap(), "ok");
        if matches!(want_ok, Value::Bool(false))
            && matches!(&got, Ok(g) if !has(dict_of(g).unwrap(), "name"))
            && let Ok(g) = &got
            && get(dict_of(g).unwrap(), "error")
                != get(dict_of(c.output.unwrap()).unwrap(), "error")
            && let Value::Str(m) = get(dict_of(g).unwrap(), "error")
            && m.to_string_lossy().starts_with("watcher.toml: ")
        {
            t.toml_wording.push(c.index);
            continue;
        }
        t.record(c, got);
    }
    t.finish(cases.len());
}

#[test]
fn manifest_vectors() {
    let v = load("watch_spec_manifest");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_manifest");
    for c in &cases {
        let got = parse_input(c.input, false).and_then(|spec| {
            let entries = manifest(&spec)?;
            let (level, reasons) = risk(&entries)?;
            let grants = grant_list(&entries)?;
            let text = describe(&spec, &entries)?;
            let mut triggers = Vec::new();
            for t in &spec.triggers {
                triggers.push(Value::str(&trigger_text(t)?));
            }
            Ok(obj(vec![
                ("manifest", Value::List(entries)),
                (
                    "risk",
                    Value::List(vec![
                        Value::str(level),
                        str_list(reasons.iter().map(String::as_str)),
                    ]),
                ),
                ("grants", Value::List(grants)),
                ("describe", Value::str(&text)),
                ("trigger_text", Value::List(triggers)),
                ("social", Value::Bool(spec.social())),
            ]))
        });
        t.record(c, got);
    }
    t.finish(cases.len());
}

#[test]
fn error_is_a_value() {
    // A crash is a value, never a panic: Python's TypeError for a list as trigger type.
    let e = Error::crash("TypeError", "unhashable type: 'list'");
    assert_eq!(e.error_type(), Some("TypeError"));
    assert!(!e.is_refusal());
}
