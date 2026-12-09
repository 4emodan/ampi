//! Risk, grants, routes, agent tools and acting rules against the stored Python results.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use common::{Tally, load};
use pyjson::Value;
use watch_spec::consts::{AGENT_FORBIDDEN_BASH, TEST_STUB_OPS, is_write, not_for_watchers};
use watch_spec::permissions::OUTSIDE_TOOLS;
use watch_spec::py::{dict_of, get, obj, str_list};
use watch_spec::step::{
    agent_acts, bash_name, is_changing_tool, migrate_keeps, propose_forbidden, step, tool_syntax_ok,
};
use watch_spec::{Error, Files, grant_list, risk, route_allowed};

fn text(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        _ => panic!("not text"),
    }
}

fn list(v: &Value) -> &[Value] {
    match v {
        Value::List(l) => l,
        _ => panic!("not a list"),
    }
}

#[test]
fn risk_vectors() {
    let v = load("watch_spec_risk");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_risk");
    for c in &cases {
        let d = dict_of(c.input).unwrap();
        let got = match &*text(get(d, "fn")) {
            "risk" => risk(list(get(d, "entries"))).map(|(level, reasons)| {
                Value::List(vec![
                    Value::str(level),
                    str_list(reasons.iter().map(String::as_str)),
                ])
            }),
            "grant_list" => grant_list(list(get(d, "entries"))).map(Value::List),
            "is_write" => Ok(Value::Bool(is_write(&text(get(d, "op"))))),
            "route_allowed" => Ok(Value::Bool(route_allowed(
                dict_of(get(d, "granted")).unwrap(),
                dict_of(get(d, "actual")).unwrap(),
            ))),
            other => panic!("unknown fn {other}"),
        };
        t.record(c, got);
    }
    t.finish(cases.len());
}

fn agent_tool(tool: &str) -> Result<Value, Error> {
    let mut files = Files::new();
    files.insert("prompts/p.md".to_owned(), Vec::new());
    let s = obj(vec![
        ("id", Value::str("a")),
        ("type", Value::str("llm")),
        ("mode", Value::str("agent")),
        ("prompt", Value::str("prompts/p.md")),
        ("tools", Value::List(vec![Value::str(tool)])),
    ]);
    let parse = match step(&s, 0, &[], &files) {
        Ok(got) => {
            let tools = get(dict_of(&got).unwrap(), "tools");
            obj(vec![
                ("ok", Value::Bool(true)),
                ("tool", list(tools)[0].clone()),
            ])
        }
        Err(e) if e.is_refusal() => obj(vec![
            ("ok", Value::Bool(false)),
            ("error", Value::str(e.message())),
        ]),
        Err(e) => return Err(e),
    };
    let name = bash_name(tool)?;
    let forbidden = name
        .as_deref()
        .is_some_and(|n| AGENT_FORBIDDEN_BASH.contains(&n));
    let groups: Vec<&str> = OUTSIDE_TOOLS
        .iter()
        .filter(|(_, tools)| tools.contains(&tool))
        .map(|(g, _)| *g)
        .collect();
    Ok(obj(vec![
        ("syntax_ok", Value::Bool(tool_syntax_ok(tool)?)),
        ("bash_name", name.as_deref().map_or(Value::Null, Value::str)),
        ("forbidden_at_parse", Value::Bool(forbidden)),
        ("parse", parse),
        ("changing", Value::Bool(is_changing_tool(tool)?)),
        ("propose_forbidden", Value::Bool(propose_forbidden(tool))),
        ("migrate_keeps", Value::Bool(migrate_keeps(tool)?)),
        ("outside_group", str_list(groups)),
    ]))
}

#[test]
fn agent_tool_vectors() {
    let v = load("watch_spec_agent_tools");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_agent_tools");
    for c in &cases {
        let tool = text(get(dict_of(c.input).unwrap(), "tool"));
        t.record(c, agent_tool(&tool));
    }
    t.finish(cases.len());
}

fn acting(d: &pyjson::Dict) -> Result<Value, Error> {
    let kind = text(get(d, "kind"));
    if kind == "agent" {
        let tools = list(get(d, "tools"));
        let mut changing = Vec::new();
        for tool in tools {
            if is_changing_tool(&text(tool))? {
                changing.push(tool.clone());
            }
        }
        return Ok(obj(vec![
            ("acts", Value::Bool(agent_acts(tools, get(d, "actions"))?)),
            ("changing_tools", Value::List(changing)),
        ]));
    }
    let op = text(get(d, "op"));
    let refused = Value::Bool(not_for_watchers(&op));
    let acts = Value::Bool(is_write(&op));
    Ok(if kind == "adapter" {
        obj(vec![
            ("refused", refused),
            ("acts", acts),
            (
                "stub_in_tests",
                Value::Bool(TEST_STUB_OPS.contains(&op.as_str())),
            ),
        ])
    } else {
        obj(vec![
            ("refused", refused),
            ("acts", acts.clone()),
            ("write", acts),
        ])
    })
}

#[test]
fn acting_vectors() {
    let v = load("watch_spec_acting");
    let cases = v.cases();
    let mut t = Tally::new("watch_spec_acting");
    for c in &cases {
        t.record(c, acting(dict_of(c.input).unwrap()));
    }
    t.finish(cases.len());
}
