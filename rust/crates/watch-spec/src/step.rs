//! Steps and declared actions (`watch_spec.py:576-752`): `_declared_action`, `_step`, `_check_social_shape` and
//! the agent-tool tables.

use pyjson::{Dict, PyStr, Value};

use crate::check::{Files, check_path_py, num, only, str_list, text};
use crate::consts::{
    AGENT_FORBIDDEN_BASH, AGENT_TOOL_RE, BASH_NAME_RE, CARD_RE, CHECKOUT_LIMIT_KEYS,
    CHECKOUT_SITE_RE, HTTPS_URL_RE, MODEL_ID_RE, MODELS, OP_RE, RUN_LIB_RE, RUN_SCRIPTS_RE,
    STEP_ID_RE, STEP_TYPES, is_write, not_for_watchers, write_op,
};
use crate::error::{Error, Result};
use crate::py::{self, dict_of, get, has, repr_str, set, text as vtext};
use crate::schema::check_schema;
use crate::template::{check_when, has_template, refs_in};

const COMMON: [&str; 5] = ["id", "type", "when", "timeout", "on_error"];

/// `_declared_action(a, where)` (`:576`): an action a script or agent step declares up front (the keeper
/// grants these with "allow all").
///
/// # Errors
/// The `SpecError` text of Python.
pub fn declared_action(a: &Value, where_: &str) -> Result<Value> {
    let needs_op = || Error::spec(format!("{where_}: each declared action needs op"));
    let Value::Dict(d) = a else {
        return Err(needs_op());
    };
    let Value::Str(op_py) = get(d, "op") else {
        return Err(needs_op());
    };
    let op = py::searchable(op_py).into_owned();
    if not_for_watchers(&op) {
        return Err(Error::spec(format!(
            "{where_}: {op} isn't available to watchers"
        )));
    }
    let info = write_op(&op);
    let mut allowed: Vec<&str> = vec!["op"];
    if let Some(info) = info {
        allowed.extend(info.route);
        allowed.extend(info.subject);
    }
    if op == "checkout.pay" {
        allowed.extend(CHECKOUT_LIMIT_KEYS);
    }
    only(d, &allowed, where_)?;
    if op.starts_with("checkout.") {
        let site_ok = match get(d, "site") {
            Value::Str(s) => CHECKOUT_SITE_RE.is_full_py(s)?,
            _ => false,
        };
        if !site_ok {
            return Err(Error::spec(format!(
                "{where_}: {op} needs site = \"https://shop.example\" (the exact site, fixed)"
            )));
        }
    }
    if op == "checkout.pay" {
        num(
            get(d, "max_amount"),
            &format!("{where_}.max_amount"),
            0.01,
            100_000.0,
        )?;
        let per_week = if has(d, "per_week") {
            get(d, "per_week").clone()
        } else {
            Value::int(1)
        };
        num(&per_week, &format!("{where_}.per_week"), 1.0, 50.0)?;
        if has(d, "per_month") {
            num(
                get(d, "per_month"),
                &format!("{where_}.per_month"),
                1.0,
                200.0,
            )?;
        }
        if has(d, "card") {
            let card_ok = match get(d, "card") {
                Value::Str(s) => CARD_RE.is_full_py(s)?,
                _ => false,
            };
            if !card_ok {
                return Err(Error::spec(format!(
                    "{where_}.card: the card entry's name, e.g. card-main"
                )));
            }
        }
        if has(d, "item") {
            text(get(d, "item"), &format!("{where_}.item"), 120, false)?;
        }
    }
    Ok(a.clone())
}

/// The agent tools a step may name: `AGENT_TOOL_RE.fullmatch(t)`.
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn tool_syntax_ok(t: &str) -> Result<bool> {
    AGENT_TOOL_RE.is_full(t)
}

/// `re.fullmatch(r"Bash\(([a-z0-9-]+):\*\)", t)`: the command a Bash tool allows.
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn bash_name(t: &str) -> Result<Option<String>> {
    Ok(BASH_NAME_RE
        .full(t)?
        .and_then(|m| m.group(1).map(str::to_owned)))
}

/// The command of `Bash(<command>...`, as `t[5:].split(":")[0]` of a tool that starts with `Bash(`.
#[must_use]
pub fn bash_command(t: &str) -> Option<&str> {
    let rest = t.strip_prefix("Bash(")?;
    Some(rest.split(':').next().unwrap_or(rest))
}

/// What the server refuses for anything proposed from now on (`server.py`): `Bash(<name>:...)` with a name in
/// `PROPOSE_FORBIDDEN_BASH`.
#[must_use]
pub fn propose_forbidden(t: &str) -> bool {
    bash_command(t).is_some_and(|c| crate::consts::PROPOSE_FORBIDDEN_BASH.contains(&c))
}

/// What `migrate.py` keeps of an old watcher's tools: it fits the syntax and is not in `AGENT_FORBIDDEN_BASH`.
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn migrate_keeps(t: &str) -> Result<bool> {
    Ok(tool_syntax_ok(t)? && !bash_command(t).is_some_and(|c| AGENT_FORBIDDEN_BASH.contains(&c)))
}

/// `AGENT_CHANGING_TOOLS.fullmatch(t)`: the tool acts (Edit, Write, Bash(...)), which makes a step high risk
/// and "acting" (a failed acting run is never retried).
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn is_changing_tool(t: &str) -> Result<bool> {
    crate::consts::AGENT_CHANGING_TOOLS.is_full(t)
}

/// `pipeline.Pipeline._agent`: `any(AGENT_CHANGING_TOOLS.fullmatch(t) for t in s["tools"]) or
/// s.get("actions")` counts the step as acting before it runs.
///
/// # Errors
/// A `TypeError` for a tool that is not text (`re` refuses it).
pub fn agent_acts(tools: &[Value], actions: &Value) -> Result<bool> {
    for t in tools {
        let Value::Str(s) = t else {
            return Err(not_a_string(t));
        };
        if crate::consts::AGENT_CHANGING_TOOLS.is_full_py(s)? {
            return Ok(true);
        }
    }
    Ok(py::truthy(actions))
}

/// `TypeError` of `re` on a non-text subject.
pub(crate) fn not_a_string(v: &Value) -> Error {
    Error::crash(
        "TypeError",
        format!(
            "expected string or bytes-like object, got '{}'",
            v.type_name()
        ),
    )
}

fn script_run(run: &PyStr, where_: &str) -> Result<String> {
    let hay = py::searchable(run).into_owned();
    if let Some(m) = RUN_LIB_RE.full(&hay)? {
        return Ok(format!("lib/{}.py", m.group(1).unwrap_or("")));
    }
    if let Some(m) = RUN_SCRIPTS_RE.full(&hay)? {
        return Ok(format!("scripts/{}.py", m.group(1).unwrap_or("")));
    }
    Err(Error::spec(format!(
        "{where_}.run: \"lib/<name>\" or \"scripts/<name>\""
    )))
}

fn declared_list(s: &Dict, where_: &str, max: usize) -> Result<Vec<Value>> {
    let too_many = || {
        Error::spec(format!(
            "{where_}.actions: a list of at most {max} declared actions"
        ))
    };
    let empty = Value::List(Vec::new());
    let given = if has(s, "actions") {
        get(s, "actions")
    } else {
        &empty
    };
    let Value::List(items) = given else {
        return Err(too_many());
    };
    if items.len() > max {
        return Err(too_many());
    }
    items
        .iter()
        .map(|a| declared_action(a, &format!("{where_}.actions")))
        .collect()
}

fn args_table(s: &Dict, where_: &str) -> Result<Value> {
    match if has(s, "args") {
        get(s, "args").clone()
    } else {
        Value::Dict(Dict::new())
    } {
        v @ Value::Dict(_) => Ok(v),
        _ => Err(Error::spec(format!("{where_}.args: must be a table"))),
    }
}

fn timeout(s: &Dict, where_: &str, default: i64, lo: f64, hi: f64) -> Result<Value> {
    let given = if has(s, "timeout") {
        get(s, "timeout").clone()
    } else {
        Value::int(default)
    };
    Ok(Value::Float(num(
        &given,
        &format!("{where_}.timeout"),
        lo,
        hi,
    )?))
}

/// `_step(s, i, earlier, files)` (`:612`): one `[[steps]]` table, checked, with its defaults filled in.
///
/// # Errors
/// The `SpecError` text of Python.
pub fn step(s: &Value, i: usize, earlier: &[String], files: &Files) -> Result<Value> {
    let mut where_ = format!("steps[{i}]");
    let Value::Dict(d) = s else {
        return Err(Error::spec(format!("{where_}: must be a table")));
    };
    let id = match get(d, "id") {
        Value::Str(sid) if STEP_ID_RE.is_full_py(sid)? => py::searchable(sid).into_owned(),
        _ => {
            return Err(Error::spec(format!(
                "{where_}: id must be lowercase letters, digits or _ (starting with a letter)"
            )));
        }
    };
    where_ = format!("step {id}");
    if earlier.contains(&id) {
        return Err(Error::spec(format!("{where_}: duplicate step id")));
    }
    let kind = match get(d, "type") {
        Value::Str(k) => k.as_str().filter(|k| STEP_TYPES.contains(k)),
        _ => None,
    }
    .ok_or_else(|| {
        Error::spec(format!(
            "{where_}: type must be one of {}",
            STEP_TYPES.join(", ")
        ))
    })?;
    let mut out = Dict::new();
    set(&mut out, "id", vtext(id.as_str()));
    set(&mut out, "type", vtext(kind));
    if has(d, "when") {
        set(
            &mut out,
            "when",
            check_when(get(d, "when"), &format!("{where_}.when"))?,
        );
    }
    let on_error = if has(d, "on_error") {
        get(d, "on_error").clone()
    } else {
        Value::str("fail")
    };
    let on_error_ok = matches!(&on_error, Value::Str(e) if e.as_str().is_some_and(|e| e == "fail" || e == "continue"));
    set(&mut out, "on_error", on_error);
    if !on_error_ok {
        return Err(Error::spec(format!(
            "{where_}: on_error is fail or continue"
        )));
    }
    let extra = |names: &[&'static str]| [&COMMON[..], names].concat();

    match kind {
        "script" => {
            only(d, &extra(&["run", "args", "actions"]), &where_)?;
            let run = text(get(d, "run"), &format!("{where_}.run"), 80, false)?;
            let path = script_run(&run, &where_)?;
            if !files.contains_key(&path) {
                return Err(Error::spec(format!(
                    "{where_}: {path} is not in the watcher's files"
                )));
            }
            let args = args_table(d, &where_)?;
            let actions = declared_list(d, &where_, 10)?;
            set(&mut out, "run", vtext(path));
            set(&mut out, "args", args);
            set(&mut out, "actions", Value::List(actions));
            set(&mut out, "timeout", timeout(d, &where_, 60, 1.0, 120.0)?);
        }
        "llm" => llm(d, &where_, files, &mut out, &extra)?,
        "adapter" => {
            only(d, &extra(&["op", "args"]), &where_)?;
            let op = text(get(d, "op"), &format!("{where_}.op"), 60, false)?;
            let op_text = py::searchable(&op).into_owned();
            if has_template(&Value::Str(op.clone()))? || !OP_RE.is_full(&op_text)? {
                return Err(Error::spec(format!(
                    "{where_}.op: an operation name like gmail.show (no templates)"
                )));
            }
            if not_for_watchers(&op_text) {
                return Err(Error::spec(format!(
                    "{where_}: {op_text} isn't available to watchers"
                )));
            }
            let args = args_table(d, &where_)?;
            set(&mut out, "op", Value::Str(op));
            set(&mut out, "args", args);
            set(&mut out, "timeout", timeout(d, &where_, 120, 1.0, 900.0)?);
        }
        "notify" => {
            only(d, &extra(&["template", "text", "format"]), &where_)?;
            if has(d, "template") == has(d, "text") {
                return Err(Error::spec(format!(
                    "{where_}: give template (a file in templates/) or text"
                )));
            }
            if has(d, "template") {
                let t = text(get(d, "template"), &format!("{where_}.template"), 80, false)?;
                let path = py::searchable(&t).into_owned();
                if !path.starts_with("templates/") || !files.contains_key(&path) {
                    return Err(Error::spec(format!(
                        "{where_}.template: a file in templates/ that exists"
                    )));
                }
                set(&mut out, "template", Value::Str(t));
            } else {
                let t = text(get(d, "text"), &format!("{where_}.text"), 4000, true)?;
                set(&mut out, "text", Value::Str(t));
            }
            let format = if has(d, "format") {
                get(d, "format").clone()
            } else {
                Value::str("rich")
            };
            let format_ok = matches!(&format, Value::Str(f) if f.as_str().is_some_and(|f| matches!(f, "rich" | "plain" | "markdown")));
            set(&mut out, "format", format);
            if !format_ok {
                return Err(Error::spec(format!(
                    "{where_}.format: rich, plain or markdown"
                )));
            }
            set(&mut out, "timeout", Value::Float(60.0));
        }
        _ => {
            only(d, &extra(&["url", "max_chars"]), &where_)?;
            let url = text(get(d, "url"), &format!("{where_}.url"), 500, false)?;
            let url_text = py::searchable(&url).into_owned();
            if has_template(&Value::Str(url.clone()))? || !HTTPS_URL_RE.is_full(&url_text)? {
                return Err(Error::spec(format!(
                    "{where_}.url: a fixed https:// address (no templates)"
                )));
            }
            let max_chars = if has(d, "max_chars") {
                get(d, "max_chars").clone()
            } else {
                Value::int(20000)
            };
            let max_chars = num(&max_chars, &format!("{where_}.max_chars"), 100.0, 200_000.0)?;
            set(&mut out, "url", Value::Str(url));
            set(&mut out, "max_chars", Value::int(max_chars as i64));
            set(&mut out, "timeout", timeout(d, &where_, 90, 5.0, 120.0)?);
        }
    }

    // References may only point at the item, the run, or steps that come earlier.
    let mut refs = Vec::new();
    for (k, v) in &out {
        if k.as_wtf8() != b"when" && k.as_wtf8() != b"schema" {
            refs.extend(refs_in(v)?);
        }
    }
    if let Some(Value::Dict(w)) = out.get(&py::key("when"))
        && let Value::Str(p) = get(w, "path")
    {
        refs.push(py::searchable(p).into_owned());
    }
    for r in refs {
        let parts: Vec<&str> = r.split('.').collect();
        if parts.first() == Some(&"steps")
            && (parts.len() < 2 || !earlier.iter().any(|e| Some(&e.as_str()) == parts.get(1)))
        {
            return Err(Error::spec(format!(
                "{where_}: {r} refers to a step that doesn't come before this one"
            )));
        }
    }
    Ok(Value::Dict(out))
}

fn llm(
    d: &Dict,
    where_: &str,
    files: &Files,
    out: &mut Dict,
    extra: &dyn Fn(&[&'static str]) -> Vec<&'static str>,
) -> Result<()> {
    only(
        d,
        &extra(&[
            "mode",
            "model",
            "prompt",
            "input",
            "schema",
            "tools",
            "max_turns",
            "actions",
        ]),
        where_,
    )?;
    let mode = if has(d, "mode") {
        get(d, "mode").clone()
    } else {
        Value::str("structured")
    };
    let agent = match &mode {
        Value::Str(m) if m.as_str() == Some("structured") => false,
        Value::Str(m) if m.as_str() == Some("agent") => true,
        _ => return Err(Error::spec(format!("{where_}.mode: structured or agent"))),
    };
    let default_model = if agent { "sonnet" } else { "haiku" };
    let model_in = if has(d, "model") {
        get(d, "model").clone()
    } else {
        Value::str(default_model)
    };
    let model = text(&model_in, &format!("{where_}.model"), 64, false)?;
    let model_text = py::searchable(&model).into_owned();
    if !MODELS.contains(&model_text.as_str()) && !MODEL_ID_RE.is_full(&model_text)? {
        return Err(Error::spec(format!(
            "{where_}.model: haiku, sonnet, opus or a full claude-\u{2026} model id"
        )));
    }
    let prompt = text(get(d, "prompt"), &format!("{where_}.prompt"), 80, false)?;
    let prompt_text = py::searchable(&prompt).into_owned();
    if !prompt_text.starts_with("prompts/") || !files.contains_key(&prompt_text) {
        return Err(Error::spec(format!(
            "{where_}.prompt: a file in prompts/ that exists, e.g. prompts/summary.md"
        )));
    }
    check_path_py(&prompt)?;
    set(out, "mode", mode);
    set(out, "model", Value::Str(model));
    set(out, "prompt", Value::Str(prompt));
    set(
        out,
        "input",
        if has(d, "input") {
            get(d, "input").clone()
        } else {
            Value::str("")
        },
    );
    if !agent {
        if has(d, "tools") || has(d, "actions") {
            return Err(Error::spec(format!(
                "{where_}: structured LLM steps have no tools or actions (use mode = \"agent\")"
            )));
        }
        let schema = check_schema(get(d, "schema"), &format!("{where_}.schema"))?;
        set(out, "schema", schema);
        set(out, "timeout", timeout(d, where_, 180, 10.0, 600.0)?);
        return Ok(());
    }
    if has(d, "schema") {
        let schema = check_schema(get(d, "schema"), &format!("{where_}.schema"))?;
        set(out, "schema", schema);
    }
    let no_tools = Value::List(Vec::new());
    let tools_in = if has(d, "tools") {
        get(d, "tools")
    } else {
        &no_tools
    };
    let tools = str_list(tools_in, &format!("{where_}.tools"), 60, 30)?;
    for t in &tools {
        let shown = py::searchable(t).into_owned();
        if !AGENT_TOOL_RE.is_full(&shown)? {
            return Err(Error::spec(format!(
                "{where_}.tools: {} isn't allowed (Read, Glob, Grep, WebSearch, WebFetch, Skill, Edit, Write or Bash(command:*))",
                repr_str(t)
            )));
        }
        if let Some(name) = bash_name(&shown)?
            && AGENT_FORBIDDEN_BASH.contains(&name.as_str())
        {
            return Err(Error::spec(format!(
                "{where_}.tools: Bash({name}:*) would let the step run anything"
            )));
        }
    }
    set(
        out,
        "tools",
        Value::List(tools.into_iter().map(Value::Str).collect()),
    );
    let actions = declared_list(d, where_, 20)?;
    set(out, "actions", Value::List(actions));
    let turns = if has(d, "max_turns") {
        get(d, "max_turns").clone()
    } else {
        Value::int(30)
    };
    let turns = num(&turns, &format!("{where_}.max_turns"), 1.0, 100.0)?;
    set(out, "max_turns", Value::int(turns as i64));
    set(out, "timeout", timeout(d, where_, 900, 30.0, 1800.0)?);
    Ok(())
}

fn is_social(op: &str) -> bool {
    crate::consts::is_social_op(op)
}

fn step_ops(s: &Dict) -> Vec<String> {
    let text_of = |v: &Value| match v {
        Value::Str(p) => py::searchable(p).into_owned(),
        _ => String::new(),
    };
    if matches!(get(s, "type"), Value::Str(t) if t.as_str() == Some("adapter")) {
        return vec![text_of(get(s, "op"))];
    }
    match get(s, "actions") {
        Value::List(items) => items
            .iter()
            .map(|a| dict_of(a).map_or_else(String::new, |a| text_of(get(a, "op"))))
            .collect(),
        _ => Vec::new(),
    }
}

fn type_is(s: &Dict, name: &str) -> bool {
    matches!(get(s, "type"), Value::Str(t) if t.as_str() == Some(name))
}

fn id_of(s: &Dict) -> String {
    match get(s, "id") {
        Value::Str(p) => py::searchable(p).into_owned(),
        _ => String::new(),
    }
}

/// Whether a checked spec reads the owner's Instagram/Threads web session (`Spec.social`, `:769`): nothing of
/// what its steps see is kept anywhere.
#[must_use]
pub fn is_social_spec(steps: &[Value]) -> bool {
    steps
        .iter()
        .filter_map(dict_of)
        .any(|s| step_ops(s).iter().any(|op| is_social(op)))
}

/// `_check_social_shape(steps)` (`:732`): a watcher that reads the owner's Instagram/Threads session (direct
/// messages) may only summarize them for the owner.
///
/// # Errors
/// The `SpecError` text of Python.
pub fn check_social_shape(steps: &[Value]) -> Result<()> {
    let dicts: Vec<&Dict> = steps.iter().filter_map(dict_of).collect();
    let Some(first) = dicts
        .iter()
        .find(|s| step_ops(s).iter().any(|op| is_social(op)))
    else {
        return Ok(());
    };
    let where_ = format!(
        "step {} reads the owner's Instagram/Threads session",
        id_of(first)
    );
    for s in dicts {
        let id = id_of(s);
        let agent = type_is(s, "llm")
            && matches!(get(s, "mode"), Value::Str(m) if m.as_str() == Some("agent"));
        if type_is(s, "web") || agent {
            return Err(Error::spec(format!(
                "{where_}: no agent or web steps in this watcher (step {id}); use a structured AI step"
            )));
        }
        if type_is(s, "notify")
            && !matches!(get(s, "format"), Value::Str(f) if f.as_str() == Some("markdown"))
        {
            return Err(Error::spec(format!(
                "{where_}: its messages must use format = \"markdown\" (step {id})"
            )));
        }
        if step_ops(s).iter().any(|op| is_write(op) || !is_social(op)) {
            return Err(Error::spec(format!(
                "{where_}: it can't change anything or use other services (step {id}); it only messages the owner"
            )));
        }
    }
    Ok(())
}
