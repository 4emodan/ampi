//! LLM output schemas (`watch_spec.py:316-412`): `check_schema`, `check_output`, `schema_prompt`; and the two
//! rules of `assistant_bridge/watch/pipeline.py` that read them: `_json_from_text` and `json_schema_for`.
//!
//! A checked schema is the dict `check_schema` returns (a `Value`), as Python holds it in the step.

use pyjson::{Dict, DumpOptions, LoadErrorKind, PyStr, Value, dumps_py, loads};

use crate::check::str_list;
use crate::consts::{ENUM_RE, FIELD_RE, LIST_RE, STEP_ID_RE};
use crate::error::{Error, Result};
use crate::pat::Pat;
use crate::py::{self, dict_of, get, has, in_list, int_of, key, obj, repr_str, set, truthy};

/// `check_schema(schema, where)` (`:323`).
///
/// # Errors
/// The `SpecError` text of Python.
pub fn check_schema(schema: &Value, where_: &str) -> Result<Value> {
    let table = match dict_of(schema) {
        Some(d) if !d.is_empty() && d.len() <= 20 => d,
        _ => {
            return Err(Error::spec(format!(
                "{where_}: schema must be a table of 1-20 fields"
            )));
        }
    };
    let mut out = Dict::new();
    for (name, kind) in table {
        let shown = py::searchable(name).into_owned();
        if !STEP_ID_RE.is_full(&shown)? {
            return Err(Error::spec(format!(
                "{where_}: bad field name {}",
                py::repr_str(name)
            )));
        }
        let field_where = format!("{where_}.{shown}");
        if let Value::List(_) = kind {
            let values = str_list(kind, &field_where, 40, 20)?;
            if values.is_empty() {
                return Err(Error::spec(format!(
                    "{field_where}: needs at least one outcome"
                )));
            }
            out.insert(
                name.clone(),
                obj(vec![
                    ("type", Value::str("enum")),
                    (
                        "values",
                        Value::List(values.into_iter().map(Value::Str).collect()),
                    ),
                    ("optional", Value::Bool(false)),
                ]),
            );
            continue;
        }
        let Value::Str(kind_text) = kind else {
            return Err(Error::spec(format!("{field_where}: unknown type")));
        };
        let spec = py::searchable(kind_text).into_owned();
        out.insert(name.clone(), field(&spec, &field_where, kind_text)?);
    }
    Ok(Value::Dict(out))
}

fn field(spec: &str, where_: &str, kind_text: &PyStr) -> Result<Value> {
    if let Some(m) = FIELD_RE.full(spec)? {
        let ty = m.group(1).unwrap_or("");
        let default = if ty == "text" { 2000 } else { 0 };
        let limit = match m.group(2) {
            Some(digits) => int_of(digits)?,
            None => default,
        };
        if ty == "text" && !(1..=8000).contains(&limit) {
            return Err(Error::spec(format!("{where_}: text length 1-8000")));
        }
        return Ok(obj(vec![
            ("type", Value::str(ty)),
            ("limit", Value::int(limit)),
            ("optional", Value::Bool(m.group(3).is_some())),
        ]));
    }
    if let Some(m) = LIST_RE.full(spec)? {
        let limit = match m.group(2) {
            Some(digits) => int_of(digits)?,
            None => 300,
        };
        return Ok(obj(vec![
            ("type", Value::str("list")),
            ("item", Value::str(m.group(1).unwrap_or(""))),
            ("limit", Value::int(limit)),
            ("count", Value::int(int_of(m.group(3).unwrap_or("0"))?)),
            ("optional", Value::Bool(m.group(4).is_some())),
        ]));
    }
    if let Some(m) = ENUM_RE.full(spec)? {
        let values = m
            .group(1)
            .unwrap_or("")
            .split('|')
            .map(Value::str)
            .collect();
        return Ok(obj(vec![
            ("type", Value::str("enum")),
            ("values", Value::List(values)),
            ("optional", Value::Bool(m.group(2).is_some())),
        ]));
    }
    Err(Error::spec(format!(
        "{where_}: unknown type {} (text:N, int, number, bool, enum[a|b], list[text:N]:COUNT, or a list of outcomes; add ? for optional)",
        repr_str(kind_text)
    )))
}

fn missing(name: &str) -> Error {
    Error::key_error(py::repr(name))
}

fn type_of(f: &Dict) -> Result<&str> {
    match get(f, "type") {
        Value::Str(t) => t.as_str().ok_or_else(|| missing("type")),
        _ => Err(missing("type")),
    }
}

/// `_scalar(kind, v, limit, where)` (`:354`).
fn scalar(kind: &str, v: &Value, limit: usize, where_: &str) -> Result<Value> {
    match kind {
        "text" => match v {
            Value::Str(s) => Ok(Value::Str(py::head(s, limit))),
            _ => Err(Error::spec(format!("{where_}: expected text"))),
        },
        "int" => match v {
            Value::Int(_) => Ok(v.clone()),
            _ => Err(Error::spec(format!("{where_}: expected a whole number"))),
        },
        "number" => match v {
            Value::Int(_) | Value::Float(_) => Ok(v.clone()),
            _ => Err(Error::spec(format!("{where_}: expected a number"))),
        },
        "bool" => match v {
            Value::Bool(_) => Ok(v.clone()),
            _ => Err(Error::spec(format!("{where_}: expected true or false"))),
        },
        _ => Err(Error::spec(format!("{where_}: unknown type"))),
    }
}

fn limit_of(f: &Dict) -> usize {
    match get(f, "limit") {
        Value::Int(n) => n
            .to_u64()
            .and_then(|n| usize::try_from(n).ok())
            .unwrap_or(0),
        _ => 0,
    }
}

/// `check_output(schema, data)` (`:374`): validates an LLM's answer against a checked schema; extra fields are
/// dropped, text is cut to its limit (code points).
///
/// # Errors
/// The `SpecError` text of Python; a `KeyError` for a schema that did not come from [`check_schema`].
pub fn check_output(schema: &Value, data: &Value) -> Result<Value> {
    let Value::Dict(answer) = data else {
        return Err(Error::spec("the answer must be a JSON object"));
    };
    let Some(fields) = dict_of(schema) else {
        return Err(Error::crash(
            "AttributeError",
            "'schema' object has no attribute 'items'",
        ));
    };
    let mut out = Dict::new();
    for (name, f) in fields {
        let Some(f) = dict_of(f) else {
            return Err(Error::crash("TypeError", "string indices must be integers"));
        };
        let shown = name.to_string_lossy().into_owned();
        let v = match answer.get(name) {
            Some(v) if !matches!(v, Value::Null) => v,
            _ => {
                if truthy(get(f, "optional")) {
                    out.insert(name.clone(), Value::Null);
                    continue;
                }
                return Err(Error::spec(format!("missing field {shown}")));
            }
        };
        let ty = type_of(f)?;
        if ty == "enum" {
            let Value::List(values) = get(f, "values") else {
                return Err(missing("values"));
            };
            if !in_list(v, values) {
                let names: Vec<String> = values
                    .iter()
                    .map(|x| match x {
                        Value::Str(s) => s.to_string_lossy().into_owned(),
                        other => py::repr_value(other),
                    })
                    .collect();
                return Err(Error::spec(format!(
                    "{shown} must be one of {}",
                    names.join(", ")
                )));
            }
            out.insert(name.clone(), v.clone());
        } else if ty == "list" {
            let Value::List(items) = v else {
                return Err(Error::spec(format!("{shown}: expected a list")));
            };
            let count = match get(f, "count") {
                Value::Int(n) => n
                    .to_u64()
                    .and_then(|n| usize::try_from(n).ok())
                    .unwrap_or(0),
                _ => return Err(missing("count")),
            };
            let item = match get(f, "item") {
                Value::Str(i) => i.to_string_lossy().into_owned(),
                _ => return Err(missing("item")),
            };
            let limit = limit_of(f);
            let kept = items
                .iter()
                .take(count)
                .map(|x| scalar(&item, x, limit, &shown))
                .collect::<Result<Vec<_>>>()?;
            out.insert(name.clone(), Value::List(kept));
        } else {
            out.insert(name.clone(), scalar(ty, v, limit_of(f), &shown)?);
        }
    }
    Ok(Value::Dict(out))
}

/// `schema_prompt(schema)` (`:399`): how the schema is explained to the model.
///
/// # Errors
/// A `KeyError` for a schema that did not come from [`check_schema`].
pub fn schema_prompt(schema: &Value) -> Result<PyStr> {
    let Some(fields) = dict_of(schema) else {
        return Err(Error::crash(
            "AttributeError",
            "'schema' object has no attribute 'items'",
        ));
    };
    let mut lines: Vec<PyStr> = Vec::new();
    for (name, f) in fields {
        let Some(f) = dict_of(f) else {
            return Err(Error::crash("TypeError", "string indices must be integers"));
        };
        let opt = if has(f, "optional") {
            if truthy(get(f, "optional")) {
                " (may be null)"
            } else {
                ""
            }
        } else {
            return Err(missing("optional"));
        };
        let mut line = PyStr::new();
        line.push_str("- \"");
        line.push_py(name);
        line.push_str("\": ");
        let ty = type_of(f)?;
        match ty {
            "enum" => {
                let values = get(f, "values");
                line.push_str("exactly one of ");
                line.push_py(
                    &dumps_py(values, &DumpOptions::no_ascii())
                        .map_err(|e| Error::crash("ValueError", e.to_string()))?,
                );
            }
            "list" => {
                line.push_str(&format!(
                    "a list of at most {} {} values",
                    py::repr_value(get(f, "count")),
                    match get(f, "item") {
                        Value::Str(s) => s.to_string_lossy().into_owned(),
                        _ => return Err(missing("item")),
                    }
                ));
            }
            "text" => {
                line.push_str(&format!(
                    "text, at most {} characters",
                    py::repr_value(get(f, "limit"))
                ));
            }
            other => line.push_str(other),
        }
        line.push_str(opt);
        lines.push(line);
    }
    Ok(py::join("\n", &lines))
}

/// Why `_json_from_text` raised.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum JsonFromTextError {
    /// `ValueError("no JSON object in the answer")`.
    NoObject,
    /// A `json.JSONDecodeError` (a `ValueError`): `str(e)` of the exception.
    Decode(String),
    /// Another `ValueError` of `json.loads` (an integer of more than 4300 digits).
    Value(String),
    /// `RecursionError` (not a `ValueError`: Python lets it through).
    Recursion(String),
}

impl JsonFromTextError {
    /// `type(e).__name__`.
    #[must_use]
    pub fn class_name(&self) -> &'static str {
        match self {
            JsonFromTextError::NoObject | JsonFromTextError::Value(_) => "ValueError",
            JsonFromTextError::Decode(_) => "JSONDecodeError",
            JsonFromTextError::Recursion(_) => "RecursionError",
        }
    }

    /// `str(e)`.
    #[must_use]
    pub fn message(&self) -> &str {
        match self {
            JsonFromTextError::NoObject => "no JSON object in the answer",
            JsonFromTextError::Decode(m)
            | JsonFromTextError::Value(m)
            | JsonFromTextError::Recursion(m) => m,
        }
    }
}

static FENCE: Pat = Pat::with_flags(r"```(?:json)?\s*(\{.*\})\s*```", 16);

/// `pipeline._json_from_text(text)` (`pipeline.py:107`): the JSON object in an AI answer, found by a fenced
/// block or the outermost braces.
///
/// # Errors
/// [`JsonFromTextError`].
pub fn json_from_text(text: &str) -> std::result::Result<Value, JsonFromTextError> {
    let stripped = pytext::strs::strip(text);
    let fenced = FENCE
        .search(stripped)
        .map_err(|e| JsonFromTextError::Value(e.to_string()))?;
    let body = fenced.as_ref().and_then(|m| m.group(1)).unwrap_or(stripped);
    let (Some(start), Some(end)) = (body.find('{'), body.rfind('}')) else {
        return Err(JsonFromTextError::NoObject);
    };
    if end < start {
        return Err(JsonFromTextError::NoObject);
    }
    let candidate = body.get(start..=end).unwrap_or("");
    loads(candidate).map_err(|e| match e.kind {
        LoadErrorKind::Decode => JsonFromTextError::Decode(e.to_string()),
        LoadErrorKind::IntDigits => JsonFromTextError::Value(e.to_string()),
        LoadErrorKind::Recursion => JsonFromTextError::Recursion(e.to_string()),
    })
}

/// `pipeline.json_schema_for(schema)` (`pipeline.py:118`): the `--json-schema` of a structured step.
///
/// # Errors
/// A `KeyError` for a schema that did not come from [`check_schema`].
pub fn json_schema_for(schema: &Value) -> Result<Value> {
    let Some(fields) = dict_of(schema) else {
        return Err(Error::crash(
            "AttributeError",
            "'schema' object has no attribute 'items'",
        ));
    };
    let mut props = Dict::new();
    let mut required = Vec::new();
    for (name, f) in fields {
        let Some(f) = dict_of(f) else {
            return Err(Error::crash("TypeError", "string indices must be integers"));
        };
        let ty = type_of(f)?;
        let mut p = match ty {
            "enum" => obj(vec![
                ("type", Value::str("string")),
                ("enum", get(f, "values").clone()),
            ]),
            "list" => {
                let item = match get(f, "item") {
                    Value::Str(s) if s.as_str() == Some("text") => obj(vec![
                        ("type", Value::str("string")),
                        ("maxLength", get(f, "limit").clone()),
                    ]),
                    Value::Str(s) if s.as_str() == Some("int") => {
                        obj(vec![("type", Value::str("integer"))])
                    }
                    Value::Str(s) if s.as_str() == Some("number") => {
                        obj(vec![("type", Value::str("number"))])
                    }
                    other => return Err(Error::key_error(py::repr_value(other))),
                };
                obj(vec![
                    ("type", Value::str("array")),
                    ("items", item),
                    ("maxItems", get(f, "count").clone()),
                ])
            }
            "text" => obj(vec![
                ("type", Value::str("string")),
                ("maxLength", get(f, "limit").clone()),
            ]),
            "int" => obj(vec![("type", Value::str("integer"))]),
            "number" => obj(vec![("type", Value::str("number"))]),
            "bool" => obj(vec![("type", Value::str("boolean"))]),
            other => return Err(Error::key_error(py::repr(other))),
        };
        if truthy(get(f, "optional")) {
            p = obj(vec![(
                "anyOf",
                Value::List(vec![p, obj(vec![("type", Value::str("null"))])]),
            )]);
        }
        props.insert(name.clone(), p);
        required.push(Value::Str(name.clone()));
    }
    let mut out = Dict::new();
    set(&mut out, "type", Value::str("object"));
    out.insert(key("properties"), Value::Dict(props));
    set(&mut out, "required", Value::List(required));
    set(&mut out, "additionalProperties", Value::Bool(false));
    Ok(Value::Dict(out))
}
