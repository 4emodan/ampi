//! Templates, conditions and LLM output schemas against the stored Python results.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use common::{Tally, load};
use pyjson::Value;
use watch_spec::py::{dict_of, get, obj, str_list};
use watch_spec::schema::JsonFromTextError;
use watch_spec::{
    Error, check_output, check_schema, check_when, condition, has_template, json_from_text,
    json_schema_for, lookup, refs_in, render, schema_prompt,
};

/// A case's context: the name of one in the file's `contexts` header, or the context itself.
fn ctx<'a>(header: &'a Value, c: &'a Value) -> &'a Value {
    match c {
        Value::Str(name) => get(
            dict_of(get(dict_of(header).unwrap(), "contexts")).unwrap(),
            &name.to_string_lossy(),
        ),
        other => other,
    }
}

#[test]
fn render_vectors() {
    let v = load("watch_spec_render");
    let header = &v.doc;
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_render");
    for c in &cases {
        let d = dict_of(c.input).unwrap();
        let got = match &*pyjson_text(get(d, "fn")) {
            "render" => render(get(d, "value"), ctx(header, get(d, "ctx"))),
            "lookup" => {
                let path = pyjson_text(get(d, "path"));
                lookup(ctx(header, get(d, "ctx")), &path).map(|f| f.cloned().unwrap_or(Value::Null))
            }
            "refs_in" => refs_in(get(d, "value")).map(|r| str_list(r.iter().map(String::as_str))),
            "has_template" => has_template(get(d, "value")).map(Value::Bool),
            other => panic!("unknown fn {other}"),
        };
        t.record(c, got);
    }
    t.finish(cases.len());
}

fn pyjson_text(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        _ => panic!("not text"),
    }
}

#[test]
fn condition_vectors() {
    let v = load("watch_spec_condition");
    let header = &v.doc;
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_condition");
    for c in &cases {
        let d = dict_of(c.input).unwrap();
        let got = if pyjson_text(get(d, "fn")) == "check_when" {
            check_when(get(d, "when"), "W")
        } else {
            condition(get(d, "when"), ctx(header, get(d, "ctx"))).map(Value::Bool)
        };
        t.record(c, got);
    }
    t.finish(cases.len());
}

#[test]
fn output_vectors() {
    let v = load("watch_spec_output");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_output");
    for c in &cases {
        let d = dict_of(c.input).unwrap();
        let schema = get(d, "schema");
        let got = match &*pyjson_text(get(d, "fn")) {
            "check_schema" => check_schema(schema, "S"),
            "check_output" => {
                check_schema(schema, "S").and_then(|s| check_output(&s, get(d, "data")))
            }
            "schema_prompt" => check_schema(schema, "S")
                .and_then(|s| schema_prompt(&s))
                .map(Value::Str),
            "json_schema_for" => check_schema(schema, "S").and_then(|s| json_schema_for(&s)),
            "json_from_text" => match json_from_text(&pyjson_text(get(d, "text"))) {
                Ok(value) => Ok(obj(vec![("ok", value)])),
                Err(JsonFromTextError::Recursion(m)) => Err(Error::crash("RecursionError", m)),
                Err(e) => Ok(obj(vec![
                    ("value_error", Value::str(e.class_name())),
                    ("message", Value::str(e.message())),
                ])),
            },
            other => panic!("unknown fn {other}"),
        };
        t.record(c, got);
    }
    t.finish(cases.len());
}
