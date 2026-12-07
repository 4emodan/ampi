//! `check_path`, `check_snapshot`, `snapshot_hash` and `trigger_identity` against the stored Python results.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use common::{Tally, entries_of, files_b64, files_of, load};
use pyjson::Value;
use watch_spec::check::check_snapshot_entries;
use watch_spec::py::{dict_of, get};
use watch_spec::{check_path_value, snapshot_hash, trigger_identity};

#[test]
fn check_path() {
    let v = load("watch_spec_check_path");
    let cases = v.cases();
    let mut t = Tally::new("check_path");
    for c in &cases {
        let p = get(dict_of(c.input).unwrap(), "p");
        // Python returns the path it accepted; the Rust function only says yes.
        t.record(c, check_path_value(p).map(|()| p.clone()));
    }
    t.finish(cases.len());
}

#[test]
fn check_snapshot() {
    let v = load("watch_spec_check_snapshot");
    let cases = v.cases();
    let mut t = Tally::new("check_snapshot");
    for c in &cases {
        let entries = entries_of(get(dict_of(c.input).unwrap(), "files"));
        let view: Vec<(&str, Option<&[u8]>)> = entries
            .iter()
            .map(|(p, d)| (p.as_str(), d.as_deref()))
            .collect();
        t.record(c, check_snapshot_entries(&view).map(|()| Value::Null));
    }
    t.finish(cases.len());
}

#[test]
fn snapshot_hash_vectors() {
    let v = load("watch_spec_snapshot_hash");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_snapshot_hash");
    for c in &cases {
        let files = files_of(get(dict_of(c.input).unwrap(), "files"));
        t.record(c, Ok(Value::str(&snapshot_hash(&files))));
    }
    t.finish(cases.len());
}

#[test]
fn snapshot_hash_older_file() {
    let v = load("snapshot_hash");
    let cases = v.cases();
    let mut t = Tally::new("snapshot_hash");
    for c in &cases {
        let files = files_b64(get(dict_of(c.input).unwrap(), "files"));
        t.record(c, Ok(Value::str(&snapshot_hash(&files))));
    }
    t.finish(cases.len());
}

#[test]
fn trigger_identity_vectors() {
    let v = load("watch_spec_trigger_identity");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_trigger_identity");
    for c in &cases {
        let trigger = get(dict_of(c.input).unwrap(), "t");
        t.record(c, trigger_identity(trigger).map(|h| Value::str(&h)));
    }
    t.finish(cases.len());
}

#[test]
fn trigger_identity_older_file() {
    let v = load("trigger_identity");
    let cases = v.cases();
    let mut t = Tally::new("trigger_identity");
    for c in &cases {
        t.record(c, trigger_identity(c.input).map(|h| Value::str(&h)));
    }
    t.finish(cases.len());
}
