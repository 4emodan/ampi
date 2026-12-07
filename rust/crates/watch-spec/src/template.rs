//! Templates and conditions (`watch_spec.py:415-512`): `lookup`, `render`, `refs_in`, `has_template`,
//! `check_when`, `condition`.

use pyjson::{PyStr, Value, as_text};

use crate::check::only;
use crate::consts::{COND_FORMS, REF_RE, WHEN_PATH_RE, WHOLE_REF_RE};
use crate::error::{Error, Result};
use crate::py::{self, dict_of, get, has, in_list, is_true, searchable, slice_bytes, truthy};

/// Python's recursion limit, less the frames around: deeper than this is a `RecursionError`.
const MAX_DEPTH: usize = 900;

fn too_deep() -> Error {
    Error::crash("RecursionError", "maximum recursion depth exceeded")
}

/// `lookup(ctx, path)` (`:421`): a dotted path through dicts and lists; `None` for anything missing or null.
/// A list is indexed by a segment that is all digits (any Unicode decimal digit; `int()` reads them).
///
/// # Errors
/// `ValueError` for a segment that is `isdigit()` but not decimal (`'²'`), as Python's `int()` raises it.
pub fn lookup<'a>(ctx: &'a Value, path: &str) -> Result<Option<&'a Value>> {
    let mut cur = ctx;
    for part in path.split('.') {
        match cur {
            Value::Dict(d) => match d.get(&PyStr::from(part)) {
                Some(next) => cur = next,
                None => return Ok(None),
            },
            Value::List(items) if pytext::strs::str_isdigit(part) => {
                let index = py::int_of_digits(part)?;
                match usize::try_from(index).ok().and_then(|i| items.get(i)) {
                    Some(next) => cur = next,
                    None => return Ok(None),
                }
            }
            _ => return Ok(None),
        }
        if matches!(cur, Value::Null) {
            return Ok(None);
        }
    }
    Ok(Some(cur))
}

/// `_as_text` of what `lookup` found (`None` is the empty text).
fn text_of_found(found: Option<&Value>) -> Result<PyStr> {
    match found {
        None => Ok(PyStr::new()),
        Some(v) => as_text(v).map_err(|e| Error::crash("ValueError", e.to_string())),
    }
}

/// `render(value, ctx)` (`:447`): fills `{{item.x}}` / `{{steps.id.field}}` references in the string leaves.
///
/// One pass, never recursive: text that a reference brings in is never searched for references again. A string
/// that is exactly one reference keeps the value's type (a list stays a list; a missing value is null). Keys are
/// never templated.
///
/// # Errors
/// `ValueError` where `str()` or `lookup` raises; `RecursionError` for nesting deeper than Python allows.
pub fn render(value: &Value, ctx: &Value) -> Result<Value> {
    render_at(value, ctx, 0)
}

fn render_at(value: &Value, ctx: &Value, depth: usize) -> Result<Value> {
    if depth > MAX_DEPTH {
        return Err(too_deep());
    }
    match value {
        Value::Str(s) => {
            let hay = searchable(s);
            if let Some(whole) = WHOLE_REF_RE.full(&hay)? {
                let path = whole.group(1).unwrap_or("");
                return Ok(lookup(ctx, path)?.cloned().unwrap_or(Value::Null));
            }
            let matches = REF_RE.finditer(&hay)?;
            if matches.is_empty() {
                return Ok(value.clone());
            }
            let mut out = PyStr::new();
            let mut last = 0;
            for m in &matches {
                let (start, end) = m.byte_span();
                out.push_py(&slice_bytes(s, last, start));
                let found = lookup(ctx, m.group(1).unwrap_or(""))?;
                out.push_py(&text_of_found(found)?);
                last = end;
            }
            out.push_py(&slice_bytes(s, last, hay.len()));
            Ok(Value::Str(out))
        }
        Value::List(items) => items
            .iter()
            .map(|v| render_at(v, ctx, depth + 1))
            .collect::<Result<Vec<_>>>()
            .map(Value::List),
        Value::Dict(d) => {
            let mut out = pyjson::Dict::with_capacity(d.len());
            for (k, v) in d {
                out.insert(k.clone(), render_at(v, ctx, depth + 1)?);
            }
            Ok(Value::Dict(out))
        }
        other => Ok(other.clone()),
    }
}

/// `refs_in(value)` (`:464`): every reference path in the string leaves, in order (dict keys are not searched).
///
/// # Errors
/// `RecursionError` for nesting deeper than Python allows.
pub fn refs_in(value: &Value) -> Result<Vec<String>> {
    let mut out = Vec::new();
    collect_refs(value, &mut out, 0)?;
    Ok(out)
}

fn collect_refs(value: &Value, out: &mut Vec<String>, depth: usize) -> Result<()> {
    if depth > MAX_DEPTH {
        return Err(too_deep());
    }
    match value {
        Value::Str(s) => {
            let hay = searchable(s);
            for m in REF_RE.finditer(&hay)? {
                out.push(m.group(1).unwrap_or("").to_owned());
            }
        }
        Value::List(items) => {
            for v in items {
                collect_refs(v, out, depth + 1)?;
            }
        }
        Value::Dict(d) => {
            for v in d.values() {
                collect_refs(v, out, depth + 1)?;
            }
        }
        _ => {}
    }
    Ok(())
}

/// `has_template(value)` (`:474`).
///
/// # Errors
/// See [`refs_in`].
pub fn has_template(value: &Value) -> Result<bool> {
    Ok(!refs_in(value)?.is_empty())
}

/// `check_when(when, where)` (`:481`): a step's `when` table, returned as a copy.
///
/// # Errors
/// The `SpecError` text of Python.
pub fn check_when(when: &Value, where_: &str) -> Result<Value> {
    let forms_text = COND_FORMS.join(", ");
    let d = match dict_of(when) {
        Some(d) if has(d, "path") => d,
        _ => {
            return Err(Error::spec(format!(
                "{where_}: when needs path and one of {forms_text}"
            )));
        }
    };
    let mut allowed = vec!["path"];
    allowed.extend(COND_FORMS);
    only(d, &allowed, where_)?;
    let path_ok = match get(d, "path") {
        Value::Str(p) => WHEN_PATH_RE.is_full_py(p)?,
        _ => false,
    };
    if !path_ok {
        return Err(Error::spec(format!(
            "{where_}: path must look like steps.<id>.<field> or item.<field>"
        )));
    }
    let forms: Vec<&str> = COND_FORMS.iter().copied().filter(|f| has(d, f)).collect();
    let [form] = forms.as_slice() else {
        return Err(Error::spec(format!(
            "{where_}: exactly one of {forms_text}"
        )));
    };
    let given = get(d, form);
    if matches!(*form, "in" | "not_in") && !matches!(given, Value::List(_)) {
        return Err(Error::spec(format!("{where_}: {form} must be a list")));
    }
    if matches!(*form, "exists" | "true" | "false") && !is_true(given) {
        return Err(Error::spec(format!("{where_}: write {form} = true")));
    }
    Ok(when.clone())
}

/// `condition(when, ctx)` (`:498`): does the condition hold? Python equality rules (`true == 1`, `1 == 1.0`).
///
/// # Errors
/// A `KeyError` for a condition without `path`, a `TypeError` where the Python code would raise one on a
/// malformed condition (a condition from `check_when` never does), and the errors of [`lookup`].
pub fn condition(when: &Value, ctx: &Value) -> Result<bool> {
    if !truthy(when) {
        return Ok(true);
    }
    let Some(d) = dict_of(when) else {
        return Err(Error::crash(
            "TypeError",
            format!(
                "{} indices must be integers or slices, not str",
                when.type_name()
            ),
        ));
    };
    if !has(d, "path") {
        return Err(Error::key_error("'path'"));
    }
    let Value::Str(path) = get(d, "path") else {
        return Err(Error::crash(
            "AttributeError",
            format!(
                "'{}' object has no attribute 'split'",
                get(d, "path").type_name()
            ),
        ));
    };
    let found = lookup(ctx, &searchable(path))?;
    let v = found.unwrap_or(&py::NULL);
    let listed = |form: &str| -> Result<&[Value]> {
        match get(d, form) {
            Value::List(items) => Ok(items),
            other => Err(Error::crash(
                "TypeError",
                format!("argument of type '{}' is not iterable", other.type_name()),
            )),
        }
    };
    if has(d, "equals") {
        return Ok(py::eq(v, get(d, "equals")));
    }
    if has(d, "in") {
        return Ok(in_list(v, listed("in")?));
    }
    if has(d, "not_in") {
        return Ok(!in_list(v, listed("not_in")?));
    }
    if has(d, "exists") {
        let empty = [
            Value::Null,
            Value::str(""),
            Value::List(Vec::new()),
            Value::Dict(pyjson::Dict::new()),
        ];
        return Ok(!in_list(v, &empty));
    }
    if has(d, "true") {
        return Ok(is_true(v));
    }
    Ok(matches!(v, Value::Bool(false)))
}
