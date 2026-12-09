//! Reading the vector files. They are read with `pyjson`, not `serde_json`, because they hold lone surrogates
//! (`\ud800`) that `serde_json` refuses.
#![allow(dead_code)]

pub mod python_cases;
pub mod python_lower;
pub mod python_sets;
pub mod python_syntax;
pub mod syntax;

use pyjson::{PyStr, Value};

pub fn vector(name: &str) -> Value {
    let path = format!(
        "{}/../../../tests/vectors/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{path}: {e}"));
    pyjson::loads(&text).unwrap_or_else(|e| panic!("{path}: {e}"))
}

pub fn get<'a>(v: &'a Value, key: &str) -> &'a Value {
    match v {
        Value::Dict(d) => d
            .get(&PyStr::from(key))
            .unwrap_or_else(|| panic!("no key {key}")),
        other => panic!("not a dict: {other:?}"),
    }
}

pub fn list(v: &Value) -> &[Value] {
    match v {
        Value::List(l) => l,
        other => panic!("not a list: {other:?}"),
    }
}

pub fn text(v: &Value) -> String {
    match v {
        Value::Str(s) => s
            .as_str()
            .unwrap_or_else(|| panic!("lone surrogate in {s:?}"))
            .to_owned(),
        other => panic!("not a str: {other:?}"),
    }
}

pub fn int(v: &Value) -> i64 {
    match v {
        Value::Int(n) => n.to_i64().unwrap_or_else(|| panic!("int too big")),
        other => panic!("not an int: {other:?}"),
    }
}
