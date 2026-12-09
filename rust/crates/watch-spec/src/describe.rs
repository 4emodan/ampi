//! What the owner reads before approving a watcher (`watch_spec.py:935-1023`): `describe`, `trigger_text`, `_c`,
//! `_route_text`.
//!
//! Known difference: the text is built as a Rust `String`, so a lone surrogate in a spec value shows as U+FFFD in
//! the reasons of `risk` and as U+E000 in `_c` (Python keeps the surrogate). TOML refuses a surrogate escape, so a
//! spec from `parse` cannot hold one; only a hand-built entry can.

use pyjson::{Dict, DumpOptions, Value, dumps_py, float};

use crate::consts::{HIDDEN_RE, risk_icon, trigger_info};
use crate::error::{Error, Result};
use crate::manifest::{grant_list, risk, s_of, targets};
use crate::parse::Spec;
use crate::py::{self, dict_of, eq, get, has, searchable, truthy};
use crate::step::{is_changing_tool, not_a_string};

fn crash_re(e: &pytext::PyReError) -> Error {
    Error::crash("re.error", e.to_string())
}

/// `_c(v, limit)` (`:940`) of a str: one clean line (no line breaks or invisible characters), cut at `limit`
/// characters with an ellipsis.
///
/// # Errors
/// A regex engine error: the pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn clean_text(text: &str, limit: usize) -> Result<String> {
    let spaced = HIDDEN_RE
        .regex()?
        .sub(text, " ", 0)
        .map_err(|e| crash_re(&e))?;
    let line = pytext::strs::split(&spaced).join(" ");
    if line.chars().count() <= limit {
        Ok(line)
    } else {
        let mut cut: String = line.chars().take(limit).collect();
        cut.push('\u{2026}');
        Ok(cut)
    }
}

/// `_c(v, limit)` of any value (`json.dumps(v, ensure_ascii=False)` for what is not text).
///
/// # Errors
/// `ValueError` where `json.dumps` raises.
pub fn c(v: &Value, limit: usize) -> Result<String> {
    let text = match v {
        Value::Str(s) => searchable(s).into_owned(),
        other => {
            let dumped =
                dumps_py(other, &DumpOptions::no_ascii()).map_err(|e| Error::from_dump(&e))?;
            searchable(&dumped).into_owned()
        }
    };
    clean_text(&text, limit)
}

/// `_route_text(route)` (`:947`).
///
/// # Errors
/// See [`c`].
pub fn route_text(route: &Dict) -> Result<String> {
    let star = Value::str("*");
    let mut parts = Vec::new();
    for (k, v) in route {
        let k = k.to_string_lossy();
        if matches!(v, Value::Null) || eq(v, &star) {
            parts.push(format!("{k}: decided at run time"));
        } else if let Value::List(items) = v {
            let shown = items.iter().map(|x| c(x, 80)).collect::<Result<Vec<_>>>()?;
            parts.push(format!("{k}: one of {}", shown.join(", ")));
        } else {
            parts.push(format!("{k}: {}", c(v, 120)?));
        }
    }
    Ok(parts.join("; "))
}

/// `format(v, "g")` of a number.
fn g(v: &Value) -> String {
    match v {
        Value::Float(f) => float::format_g(*f),
        Value::Int(n) => n
            .to_f64()
            .map_or_else(|| py::repr_value(v), float::format_g),
        other => py::repr_value(other),
    }
}

fn items_of(v: &Value) -> &[Value] {
    match v {
        Value::List(items) => items,
        _ => &[],
    }
}

/// `trigger_text(t)` (`:959`).
///
/// # Errors
/// A `KeyError` for a trigger that lacks a field (a trigger from `parse` never does).
pub fn trigger_text(t: &Value) -> Result<String> {
    let Some(d) = dict_of(t) else {
        return Err(Error::crash("TypeError", "trigger is not a table"));
    };
    let kind = s_of(get(d, "type"));
    match kind.as_str() {
        "time.every" => return Ok(format!("every {} min", g(get(d, "minutes")))),
        "time.at" => {
            let days = items_of(get(d, "days"));
            let shown = if days.len() == 7 {
                "every day".to_owned()
            } else {
                days.iter().map(s_of).collect::<Vec<_>>().join(", ")
            };
            let at = items_of(get(d, "at"))
                .iter()
                .map(s_of)
                .collect::<Vec<_>>()
                .join(", ");
            return Ok(format!("at {at} ({shown})"));
        }
        "manual" => return Ok("when you ask".to_owned()),
        _ => {}
    }
    let info = trigger_info(&kind).ok_or_else(|| Error::key_error(py::repr(&kind)))?;
    let what = match kind.as_str() {
        "gmail.new" => "new email",
        "todoist.new" => "new Todoist task",
        "telegram.new" => "new Telegram message",
        "youtube.new" => "new YouTube upload",
        "threads.reply" => "new Threads reply",
        "instagram.comment" => "new Instagram comment",
        "web.change" => "page change",
        _ => "notification on Ampi's phone",
    };
    let ignore = if truthy(get(d, "ignore")) {
        format!(
            ", ignoring lines matching {} pattern(s)",
            items_of(get(d, "ignore")).len()
        )
    } else {
        String::new()
    };
    let source = match info.source {
        Some(src) => format!(" ({})", c(get(d, src), 120)?),
        None => String::new(),
    };
    Ok(format!(
        "{what}{source}, checked every {} min{ignore}",
        g(get(d, "every_minutes"))
    ))
}

fn when_suffix(s: &Dict) -> String {
    if has(s, "when") {
        let path = dict_of(get(s, "when")).map_or_else(String::new, |w| s_of(get(w, "path")));
        format!(" (only if {path} \u{2026})")
    } else {
        String::new()
    }
}

fn step_line(s: &Dict) -> Result<String> {
    let id = s_of(get(s, "id"));
    let cond = when_suffix(s);
    let ty = s_of(get(s, "type"));
    let mode = s_of(get(s, "mode"));
    Ok(if ty == "script" {
        let actions = items_of(get(s, "actions"));
        let acts = if actions.is_empty() {
            String::new()
        } else {
            let ops: Vec<String> = actions
                .iter()
                .map(|a| dict_of(a).map_or_else(String::new, |a| s_of(get(a, "op"))))
                .collect();
            format!(", may ask for: {}", ops.join(", "))
        };
        format!("  {id}: script {}{acts}{cond}", s_of(get(s, "run")))
    } else if ty == "llm" && mode == "structured" {
        let outcomes = dict_of(get(s, "schema")).and_then(|schema| {
            schema.values().find_map(|f| {
                let f = dict_of(f)?;
                (s_of(get(f, "type")) == "enum").then(|| get(f, "values"))
            })
        });
        let listed = match outcomes {
            Some(values) if truthy(values) => {
                let shown = items_of(values)
                    .iter()
                    .map(|o| c(o, 40))
                    .collect::<Result<Vec<_>>>()?;
                format!(" one of {}", shown.join("/"))
            }
            _ => String::new(),
        };
        format!(
            "  {id}: AI ({}, no tools) answers{listed}{cond}",
            s_of(get(s, "model"))
        )
    } else if ty == "llm" {
        let tools: Vec<String> = items_of(get(s, "tools")).iter().map(s_of).collect();
        let tools = if tools.is_empty() {
            "none".to_owned()
        } else {
            tools.join(", ")
        };
        format!(
            "  {id}: AI agent ({}) with tools: {tools}{cond}",
            s_of(get(s, "model"))
        )
    } else if ty == "adapter" {
        let (route, _) = targets(&s_of(get(s, "op")), get(s, "args"))?;
        let extra = match dict_of(&route) {
            Some(r) if !r.is_empty() => format!(" \u{2192} {}", route_text(r)?),
            _ => String::new(),
        };
        format!("  {id}: {}{extra}{cond}", s_of(get(s, "op")))
    } else if ty == "notify" {
        format!("  {id}: message to you{cond}")
    } else {
        format!("  {id}: read {}{cond}", c(get(s, "url"), 200)?)
    })
}

fn caps(lim: &Dict) -> Result<String> {
    let mut out = format!(
        " (at most {} per purchase, {}/week",
        g(get(lim, "max_amount")),
        py::repr_value(get(lim, "per_week"))
    );
    if truthy(get(lim, "per_month")) {
        out.push_str(&format!(
            ", {}/month",
            py::repr_value(get(lim, "per_month"))
        ));
    }
    if truthy(get(lim, "card")) {
        out.push_str(&format!(", card {}", c(get(lim, "card"), 30)?));
    }
    if truthy(get(lim, "item")) {
        out.push_str(&format!(", for {}", c(get(lim, "item"), 60)?));
    }
    out.push(')');
    Ok(out)
}

/// An entry of the manifest asks for an agent that can change things.
fn agent_can_act(entries: &[Value]) -> Result<bool> {
    for e in entries {
        let Some(e) = dict_of(e) else { continue };
        if s_of(get(e, "kind")) == "llm" && s_of(get(e, "mode")) == "agent" {
            for t in items_of(get(e, "tools")) {
                let Value::Str(s) = t else {
                    return Err(not_a_string(t));
                };
                if is_changing_tool(&searchable(s))? {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

/// `describe(spec, entries)` (`:977`): the text the owner approves.
///
/// # Errors
/// `KeyError`/`TypeError` where the Python code raises them on entries that do not fit the spec.
pub fn describe(spec: &Spec, entries: &[Value]) -> Result<String> {
    let (level, reasons) = risk(entries)?;
    let icon = risk_icon(level).ok_or_else(|| Error::key_error(py::repr(level)))?;
    let mut lines = vec![format!("Risk: {icon} {level}")];
    let mut seen: Vec<&String> = Vec::new();
    for r in &reasons {
        if !seen.contains(&r) {
            seen.push(r);
            lines.push(format!("  \u{b7} {r}"));
        }
    }
    let when = spec
        .triggers
        .iter()
        .map(trigger_text)
        .collect::<Result<Vec<_>>>()?;
    lines.push(format!("When: {}", when.join("; ")));
    lines.push("Steps:".to_owned());
    for s in &spec.steps {
        if let Some(s) = dict_of(s) {
            lines.push(step_line(s)?);
        }
    }
    let grants = grant_list(entries)?;
    if grants.is_empty() {
        if agent_can_act(entries)? {
            lines.push(
                "Its AI step can act: it asks you each time, except changing email labels with \"allow all\"."
                    .to_owned(),
            );
        } else {
            lines.push("It changes nothing: it only reads and messages you.".to_owned());
        }
    } else {
        lines.push("Actions it can take (granted together with \"allow all\"):".to_owned());
        for gr in &grants {
            let Some(gr) = dict_of(gr) else { continue };
            let lim = get(gr, "limits");
            let caps_text = match dict_of(lim) {
                Some(l) if !l.is_empty() => caps(l)?,
                _ => String::new(),
            };
            let route_part = match dict_of(get(gr, "route")) {
                Some(r) if !r.is_empty() => format!(" \u{2192} {}", route_text(r)?),
                _ => String::new(),
            };
            lines.push(format!(
                "  \u{b7} {}{route_part}{caps_text}",
                s_of(get(gr, "op"))
            ));
        }
    }
    if !spec.uses.is_empty() {
        let shown = spec
            .uses
            .iter()
            .map(|u| clean_text(u, 60))
            .collect::<Result<Vec<_>>>()?;
        lines.push(format!(
            "Personal info it may use (filled or searched by the server; it never sees the values): {}",
            shown.join(", ")
        ));
    }
    let lim = &spec.limits;
    lines.push(format!(
        "Limits: {} runs, {} AI calls, {} actions a day",
        lim.runs_per_day, lim.llm_calls_per_day, lim.actions_per_day
    ));
    Ok(lines.join("\n"))
}
