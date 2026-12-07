//! `tests/vectors/watch_spec_pyjson.json` and the `json.dumps` texts of `tests/vectors/json_text.json`, byte for byte.
//! The vector files are read with `pyjson::loads` itself: they hold lone surrogates, which `serde_json` refuses.

// The helpers are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints.
#![allow(clippy::unwrap_used, clippy::expect_used)]

use pyjson::{DumpOptions, LoadErrorKind, PyStr, Value, as_text, dumps_py, loads};

fn vector(name: &str) -> Value {
    let path = format!(
        "{}/../../../tests/vectors/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{path}: {e}"));
    loads(&text).unwrap_or_else(|e| panic!("{path}: {e}"))
}

fn get<'a>(v: &'a Value, key: &str) -> &'a Value {
    match v {
        Value::Dict(d) => d
            .get(&PyStr::from(key))
            .unwrap_or_else(|| panic!("no key {key}")),
        other => panic!("not a dict: {other:?}"),
    }
}

fn find<'a>(v: &'a Value, key: &str) -> Option<&'a Value> {
    match v {
        Value::Dict(d) => d.get(&PyStr::from(key)),
        _ => None,
    }
}

fn list(v: &Value) -> &[Value] {
    match v {
        Value::List(l) => l,
        other => panic!("not a list: {other:?}"),
    }
}

fn pystr(v: &Value) -> &PyStr {
    match v {
        Value::Str(s) => s,
        other => panic!("not a str: {other:?}"),
    }
}

#[test]
fn watch_spec_pyjson_vectors() {
    let doc = vector("watch_spec_pyjson.json");
    let cases = list(get(&doc, "cases"));
    assert_eq!(cases.len(), 88);
    let (mut loaded, mut refused) = (0, 0);
    for case in cases {
        let text = pystr(get(get(case, "input"), "text"))
            .as_str()
            .expect("the input text is a plain str")
            .to_owned();
        let out = get(case, "output");
        if let Some(kind) = find(out, "loads_error") {
            assert_eq!(pystr(kind).to_string_lossy(), "JSONDecodeError");
            let err = loads(&text).expect_err(&text);
            assert_eq!(err.kind, LoadErrorKind::Decode, "{text:?}");
            // str(JSONDecodeError): "msg: line L column C (char P)"
            assert_eq!(
                &PyStr::from(err.to_string()),
                pystr(get(out, "message")),
                "error text of {text:?}"
            );
            refused += 1;
            continue;
        }
        let v = loads(&text).unwrap_or_else(|e| panic!("{text:?}: {e}"));
        let default = dumps_py(&v, &DumpOptions::default()).unwrap();
        assert_eq!(&default, pystr(get(out, "dumps")), "dumps of {text:?}");
        let no_ascii = dumps_py(&v, &DumpOptions::no_ascii()).unwrap();
        assert_eq!(
            &no_ascii,
            pystr(get(out, "dumps_no_ascii")),
            "dumps ensure_ascii=False of {text:?}"
        );
        let sorted = dumps_py(&v, &DumpOptions::sorted()).unwrap();
        assert_eq!(
            &sorted,
            pystr(get(out, "dumps_sorted")),
            "dumps sort_keys of {text:?}"
        );
        assert_eq!(
            v.type_name(),
            pystr(get(out, "type")).to_string_lossy(),
            "type of {text:?}"
        );
        let as_text = as_text(&v).unwrap();
        assert_eq!(&as_text, pystr(get(out, "as_text")), "_as_text of {text:?}");
        loaded += 1;
    }
    assert_eq!((loaded, refused), (62, 26));
}

/// Applies the writer's `dumps` call to `value` and compares with the text stored in the database column.
fn check(case: usize, column: &str, expected: &Value, value: &Value, opts: &DumpOptions) {
    let got = dumps_py(value, opts).unwrap();
    assert_eq!(&got, pystr(expected), "case {case}: {column}");
}

#[test]
fn json_text_vectors_for_the_columns_that_are_a_plain_dumps_of_an_argument() {
    let doc = vector("json_text.json");
    let default = DumpOptions::default();
    let no_ascii = DumpOptions::no_ascii();
    let mut checked = 0;
    for (n, case) in list(get(&doc, "cases")).iter().enumerate() {
        let input = get(case, "input");
        let writer = pystr(get(input, "writer")).to_string_lossy().into_owned();
        let args = get(input, "args");
        let out = get(case, "output");
        match writer.as_str() {
            // approvals: ops always; the other columns are stored only when not empty (None otherwise)
            "approvals.add" => {
                for col in ["ops", "grants", "choices", "confirm_keys", "meta", "card"] {
                    match get(out, col) {
                        Value::Null => {}
                        expected => {
                            check(n, col, expected, get(args, col), &default);
                            checked += 1;
                        }
                    }
                }
            }
            "permissions.remember" => {
                check(
                    n,
                    "notes.value",
                    get(out, "notes.value"),
                    get(args, "value"),
                    &default,
                );
                checked += 1;
            }
            "telegram_store.log_write" => {
                check(
                    n,
                    "writes.message_ids",
                    get(out, "writes.message_ids"),
                    get(args, "ids"),
                    &default,
                );
                checked += 1;
            }
            "bridge_store" => {
                check(
                    n,
                    "conversations.skills",
                    get(out, "conversations.skills"),
                    get(args, "skills"),
                    &default,
                );
                check(
                    n,
                    "watch_state.state",
                    get(out, "watch_state.state"),
                    get(args, "state"),
                    &default,
                );
                checked += 2;
            }
            "watchdb" => {
                // wt_triggers.state: defaults; wt_items.item and wt_parked.ctx: ensure_ascii=False
                if let Some(expected) = find(out, "wt_triggers.state") {
                    check(
                        n,
                        "wt_triggers.state",
                        expected,
                        get(args, "state"),
                        &default,
                    );
                    checked += 1;
                }
                if let Some(expected) = find(out, "wt_parked.ctx") {
                    check(n, "wt_parked.ctx", expected, get(args, "ctx"), &no_ascii);
                    checked += 1;
                }
                let item = get(args, "item");
                check(
                    n,
                    "wt_items.item",
                    get(out, "wt_items.item"),
                    item,
                    &no_ascii,
                );
                // disowning sets item["owner"] = False (a new key goes last, an existing one keeps its place)
                let mut disowned = item.clone();
                if let Value::Dict(d) = &mut disowned {
                    d.insert(PyStr::from("owner"), Value::Bool(false));
                }
                check(
                    n,
                    "wt_items.item after disown",
                    get(out, "wt_items.item after disown"),
                    &disowned,
                    &no_ascii,
                );
                checked += 2;
            }
            "keeper" => {
                // proposals.manifest and watchers.manifest are json.dumps(entries); audit.detail is
                // json.dumps(detail, ensure_ascii=False). (snapshots.files and the grants rows are not a
                // dumps of one argument; the grants' route/limits texts are covered by the cases above.)
                let entries = get(args, "entries");
                check(
                    n,
                    "proposals.manifest",
                    get(out, "proposals.manifest"),
                    entries,
                    &default,
                );
                check(
                    n,
                    "watchers.manifest",
                    get(out, "watchers.manifest"),
                    entries,
                    &default,
                );
                checked += 2;
                if let Some(expected) = find(out, "audit.detail") {
                    check(n, "audit.detail", expected, get(args, "detail"), &no_ascii);
                    checked += 1;
                }
            }
            other => panic!("case {n}: unknown writer {other}"),
        }
    }
    assert!(checked >= 60, "only {checked} column texts compared");
}
