//! Random patterns against Python 3.12.3, for a run by hand: `gen_python_syntax.py --json PATH COUNT SEED` writes
//! the cases (a pattern, flags and what Python did), and
//! `AMPI_SYNTAX_FUZZ=PATH cargo test -p pytext --test regex_syntax_fuzz -- --ignored` checks them with the same
//! comparison as `regex_syntax.rs`. Not part of the default run: it needs a file made by Python.

// The helpers are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints.
#![allow(clippy::unwrap_used, clippy::expect_used)]

mod common;

use common::syntax::{Run, Spans, Verdict, Want, check};
use serde_json::Value;

fn leak(s: &str) -> &'static str {
    Box::leak(s.to_owned().into_boxed_str())
}

fn spans(v: &Value) -> Spans {
    let list = v.as_array()?;
    let spans: Vec<Option<(usize, usize)>> = list
        .iter()
        .map(|s| {
            let pair = s.as_array()?;
            Some((
                usize::try_from(pair.first()?.as_u64()?).ok()?,
                usize::try_from(pair.get(1)?.as_u64()?).ok()?,
            ))
        })
        .collect();
    Some(Box::leak(spans.into_boxed_slice()))
}

fn want(v: &Value) -> Want {
    if let Some(exc) = v.get("err").and_then(Value::as_str) {
        let msg = v.get("msg").and_then(Value::as_str).unwrap();
        let pos = v
            .get("pos")
            .and_then(Value::as_u64)
            .map(|p| usize::try_from(p).unwrap());
        return Want::Err(leak(exc), leak(msg), pos);
    }
    let groups = usize::try_from(v.get("groups").and_then(Value::as_u64).unwrap()).unwrap();
    let names: Vec<(&'static str, usize)> = v
        .get("names")
        .and_then(Value::as_array)
        .unwrap()
        .iter()
        .map(|n| {
            let n = n.as_array().unwrap();
            (
                leak(n[0].as_str().unwrap()),
                usize::try_from(n[1].as_u64().unwrap()).unwrap(),
            )
        })
        .collect();
    let runs: Vec<Run> = v
        .get("runs")
        .and_then(Value::as_array)
        .unwrap()
        .iter()
        .map(|r| {
            let r = r.as_array().unwrap();
            (leak(r[0].as_str().unwrap()), spans(&r[1]), spans(&r[2]))
        })
        .collect();
    Want::Ok(
        groups,
        Box::leak(names.into_boxed_slice()),
        Box::leak(runs.into_boxed_slice()),
    )
}

#[test]
#[ignore = "needs AMPI_SYNTAX_FUZZ=<file made by gen_python_syntax.py --json>"]
fn random_patterns_agree_with_python() {
    let Ok(path) = std::env::var("AMPI_SYNTAX_FUZZ") else {
        panic!("set AMPI_SYNTAX_FUZZ to the file made by gen_python_syntax.py --json");
    };
    let text = std::fs::read_to_string(&path).unwrap();
    let (mut failures, mut refused, mut total) = (Vec::new(), 0, 0);
    for line in text.lines() {
        let v: Value = serde_json::from_str(line).unwrap();
        let pattern = v.get("pattern").and_then(Value::as_str).unwrap();
        let flags = u32::try_from(v.get("flags").and_then(Value::as_u64).unwrap()).unwrap();
        total += 1;
        match check(pattern, flags, &want(v.get("want").unwrap())) {
            Ok(Verdict::Same) => {}
            Ok(Verdict::Refused(_)) => refused += 1,
            Err(e) => failures.push(e),
        }
    }
    eprintln!(
        "{total} cases, {refused} refused as known differences, {} differ",
        failures.len()
    );
    assert!(
        failures.is_empty(),
        "{} of {total} differ:\n{}",
        failures.len(),
        failures
            .iter()
            .take(60)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
}
