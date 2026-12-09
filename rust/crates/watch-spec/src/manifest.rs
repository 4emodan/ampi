//! The manifest and the risk level (`watch_spec.py:822-932`): `manifest`, `risk`, `grant_list`, `route_allowed`.
//!
//! Manifest entries are dicts in Python's shape and key order ([`pyjson::Value`]), because the keeper compares and
//! stores them as JSON; `risk` and `grant_list` read entries a caller built by hand, with Python's `KeyError`
//! for a missing field. A lone surrogate in a hand-built entry shows as U+FFFD in the reasons of `risk`.

use pyjson::{Dict, Value};

use crate::consts::{Level, is_write, write_op};
use crate::error::{Error, Result};
use crate::parse::Spec;
use crate::py::{self, NULL, dict_of, eq, get, has, in_list, obj, set, truthy};
use crate::step::{is_changing_tool, not_a_string};
use crate::template::has_template_at;

/// `str(v)` of a JSON-shaped value (a lone surrogate in a str shows as U+FFFD: reasons are Rust `String`s).
pub(crate) fn s_of(v: &Value) -> String {
    py::str_of(v)
}

/// `_targets(op, args)` (`:824`): the route and subject arguments of a write operation, `null` where the value is
/// a template (decided at run time).
///
/// # Errors
/// `RecursionError` for a value nested deeper than Python allows.
pub fn targets(op: &str, args: &Value) -> Result<(Value, Value)> {
    targets_at(op, args, 1)
}

/// [`targets`] called with `caller_frames` Python frames in use (`1` from module level, `2` from `manifest`).
fn targets_at(op: &str, args: &Value, caller_frames: usize) -> Result<(Value, Value)> {
    let Some(info) = write_op(op) else {
        return Ok((Value::Dict(Dict::new()), Value::Dict(Dict::new())));
    };
    let Some(args_d) = dict_of(args) else {
        return Err(py::attribute_error(args, "get"));
    };
    let pick = |names: &[&str]| -> Result<Value> {
        let mut out = Dict::new();
        for k in names {
            if has(args_d, k) {
                let v = get(args_d, k);
                set(
                    &mut out,
                    k,
                    // `_targets` is one frame deeper than its caller, and calls `has_template`
                    if has_template_at(v, caller_frames + 1)? {
                        Value::Null
                    } else {
                        v.clone()
                    },
                );
            }
        }
        Ok(Value::Dict(out))
    };
    Ok((pick(info.route)?, pick(info.subject)?))
}

fn as_float(v: &Value) -> Value {
    match v {
        Value::Int(n) => Value::Float(n.to_f64().unwrap_or(f64::INFINITY)),
        Value::Float(f) => Value::Float(*f),
        other => other.clone(),
    }
}

fn as_int(v: &Value) -> Value {
    match v {
        Value::Float(f) => Value::int(*f as i64),
        other => other.clone(),
    }
}

/// `_declared_entries(s, by)` (`:833`).
fn declared_entries(s: &Dict, by: &str) -> Vec<Value> {
    let star = Value::str("*");
    let Value::List(actions) = get(s, "actions") else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for a in actions {
        let Some(a) = dict_of(a) else { continue };
        let op = s_of(get(a, "op"));
        let routes = write_op(&op).map_or(&[][..], |i| i.route);
        let mut route = Dict::new();
        for k in routes {
            let given = if has(a, k) { get(a, k) } else { &star };
            set(
                &mut route,
                k,
                if eq(given, &star) {
                    Value::Null
                } else {
                    get(a, k).clone()
                },
            );
        }
        let mut entry = Dict::new();
        set(&mut entry, "kind", Value::str("action"));
        set(&mut entry, "step", get(s, "id").clone());
        set(&mut entry, "op", get(a, "op").clone());
        set(&mut entry, "write", Value::Bool(is_write(&op)));
        set(&mut entry, "route", Value::Dict(route));
        set(&mut entry, "subject", Value::Dict(Dict::new()));
        set(&mut entry, "declared_by", Value::str(by));
        if op == "checkout.pay" {
            let mut limits = Dict::new();
            set(&mut limits, "max_amount", as_float(get(a, "max_amount")));
            let per_week = if has(a, "per_week") {
                as_int(get(a, "per_week"))
            } else {
                Value::int(1)
            };
            set(&mut limits, "per_week", per_week);
            if has(a, "per_month") {
                set(&mut limits, "per_month", as_int(get(a, "per_month")));
            }
            if truthy(get(a, "card")) {
                set(&mut limits, "card", get(a, "card").clone());
            }
            if truthy(get(a, "item")) {
                set(&mut limits, "item", get(a, "item").clone());
            }
            set(&mut entry, "limits", Value::Dict(limits));
        }
        out.push(Value::Dict(entry));
    }
    out
}

/// `manifest(spec)` (`:850`): everything the watcher can do. Route values: a fixed value, a list (allowlist),
/// `"*"` or `null` (variable).
///
/// # Errors
/// `RecursionError` for a value nested deeper than Python allows.
pub fn manifest(spec: &Spec) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    if !spec.uses.is_empty() {
        out.push(obj(vec![
            ("kind", Value::str("uses")),
            ("uses", py::str_list(spec.uses.iter().map(String::as_str))),
        ]));
    }
    for t in &spec.triggers {
        let Some(t) = dict_of(t) else { continue };
        let mut entry = Dict::new();
        set(&mut entry, "kind", Value::str("trigger"));
        set(&mut entry, "type", get(t, "type").clone());
        for (k, v) in t {
            if k.as_wtf8() != b"type" {
                entry.insert(k.clone(), v.clone());
            }
        }
        out.push(Value::Dict(entry));
    }
    for s in &spec.steps {
        let Some(s) = dict_of(s) else { continue };
        let ty = s_of(get(s, "type"));
        let id = get(s, "id").clone();
        match ty.as_str() {
            "adapter" => {
                let op = s_of(get(s, "op"));
                let (route, subject) = targets_at(&op, get(s, "args"), 2)?;
                out.push(obj(vec![
                    ("kind", Value::str("action")),
                    ("step", id),
                    ("op", get(s, "op").clone()),
                    ("write", Value::Bool(is_write(&op))),
                    ("route", route),
                    ("subject", subject),
                ]));
            }
            "script" => {
                out.push(obj(vec![
                    ("kind", Value::str("script")),
                    ("step", id),
                    ("run", get(s, "run").clone()),
                ]));
                out.extend(declared_entries(s, "script"));
            }
            "llm" => {
                let agent = s_of(get(s, "mode")) == "agent";
                let mut entry = Dict::new();
                set(&mut entry, "kind", Value::str("llm"));
                set(&mut entry, "step", id);
                set(&mut entry, "mode", get(s, "mode").clone());
                set(&mut entry, "model", get(s, "model").clone());
                if agent {
                    set(&mut entry, "tools", get(s, "tools").clone());
                }
                out.push(Value::Dict(entry));
                if agent {
                    out.extend(declared_entries(s, "agent"));
                }
            }
            "web" => out.push(obj(vec![
                ("kind", Value::str("web")),
                ("step", id),
                ("url", get(s, "url").clone()),
            ])),
            _ => out.push(obj(vec![("kind", Value::str("notify")), ("step", id)])),
        }
    }
    Ok(out)
}

fn need<'a>(d: &'a Dict, k: &str) -> Result<&'a Value> {
    d.get(&py::key(k))
        .ok_or_else(|| Error::key_error(py::repr(k)))
}

fn entry_dict(e: &Value) -> Result<&Dict> {
    dict_of(e).ok_or_else(|| py::subscript_error(e))
}

fn is_str(v: &Value, s: &str) -> bool {
    matches!(v, Value::Str(x) if x.as_str() == Some(s))
}

/// `AGENT_CHANGING_TOOLS.fullmatch(t)` of a tool value.
fn changing(t: &Value) -> Result<bool> {
    match t {
        Value::Str(s) => is_changing_tool(&py::searchable(s)),
        other => Err(not_a_string(other)),
    }
}

/// `risk(entries)` (`:882`): `("low" | "medium" | "high", reasons)`. The level only rises; every bump above
/// `low` adds its reason, duplicates included.
///
/// # Errors
/// `KeyError` for an entry that lacks a field the Python code reads, or an operation that is not a write
/// operation but is marked as one.
pub fn risk(entries: &[Value]) -> Result<(&'static str, Vec<String>)> {
    let order = ["low", "medium", "high"];
    let mut level = 0usize;
    let mut reasons: Vec<String> = Vec::new();
    let mut bump = |to: &str, why: String| {
        let rank = order.iter().position(|x| *x == to).unwrap_or(0);
        if rank > level {
            level = rank;
        }
        if to != "low" {
            reasons.push(why);
        }
    };
    for e in entries {
        let d = entry_dict(e)?;
        let kind = need(d, "kind")?;
        if is_str(kind, "action") && truthy(need(d, "write")?) {
            let op_value = need(d, "op")?;
            let op = s_of(op_value);
            if let Some(e) = py::unhashable(op_value) {
                return Err(e);
            }
            let info = match op_value {
                Value::Str(_) => write_op(&op),
                _ => None,
            }
            .ok_or_else(|| Error::key_error(py::repr_value(op_value)))?;
            let how = if info.level == Level::High {
                "high-impact action"
            } else {
                "changes something"
            };
            bump(info.level.as_str(), format!("{op} ({how})"));
            let route_value = need(d, "route")?;
            let Value::Dict(route) = route_value else {
                return Err(py::attribute_error(route_value, "items"));
            };
            let variable: Vec<String> = route
                .iter()
                .filter(|(_, v)| matches!(v, Value::Null) || eq(v, &Value::str("*")))
                .map(|(k, _)| k.to_string_lossy().into_owned())
                .collect();
            if !variable.is_empty() {
                bump(
                    "high",
                    format!(
                        "{op}: where it goes ({}) is decided at run time",
                        variable.join(", ")
                    ),
                );
            }
        } else if is_str(kind, "llm") && is_str(need(d, "mode")?, "agent") {
            // `for t in e["tools"]`: a list gives its items, a str its characters, a dict its keys
            let tools: Vec<Value> = match need(d, "tools")? {
                Value::List(items) => items.clone(),
                Value::Str(s) => s
                    .code_points()
                    .map(|cp| Value::str(&char::from_u32(cp).unwrap_or('\u{E000}').to_string()))
                    .collect(),
                Value::Dict(keys) => keys.keys().map(|k| Value::Str(k.clone())).collect(),
                other => return Err(py::not_iterable(other)),
            };
            let mut acting = Vec::new();
            for t in &tools {
                if changing(t)? {
                    acting.push(s_of(t));
                }
            }
            let step = s_of(need(d, "step")?);
            if acting.is_empty() {
                bump(
                    "medium",
                    format!("step {step}: an AI agent (read-only tools)"),
                );
            } else {
                bump(
                    "high",
                    format!(
                        "step {step}: an AI agent with tools that act ({})",
                        acting.join(", ")
                    ),
                );
            }
        }
    }
    Ok((order.get(level).copied().unwrap_or("low"), reasons))
}

/// `grant_list(entries)` (`:910`): what "allow all" grants: one entry per write action, with its fixed (or
/// allowlisted) routes.
///
/// # Errors
/// `KeyError` for an entry that lacks a field the Python code reads.
pub fn grant_list(entries: &[Value]) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    for e in entries {
        let d = entry_dict(e)?;
        if is_str(need(d, "kind")?, "action") && truthy(need(d, "write")?) {
            let mut g = Dict::new();
            set(&mut g, "op", need(d, "op")?.clone());
            set(&mut g, "step", need(d, "step")?.clone());
            set(&mut g, "route", need(d, "route")?.clone());
            if has(d, "limits") {
                set(&mut g, "limits", get(d, "limits").clone());
            }
            out.push(Value::Dict(g));
        }
    }
    Ok(out)
}

/// `route_allowed(granted, actual)` (`:920`): does an action's actual route fit a granted route? Fixed values
/// must match exactly (`==`), an allowlist must contain the value, `"*"` / `null` allows anything.
#[must_use]
pub fn route_allowed(granted: &Dict, actual: &Dict) -> bool {
    let star = Value::str("*");
    for (k, g) in granted {
        let v = actual.get(k).unwrap_or(&NULL);
        if matches!(g, Value::Null) || eq(g, &star) {
            continue;
        }
        let fits = match g {
            Value::List(items) => in_list(v, items),
            other => eq(v, other),
        };
        if !fits {
            return false;
        }
    }
    true
}
