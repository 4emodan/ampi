//! Templates and conditions (`watch_spec.py:415-512`): `lookup`, `render`, `refs_in`, `has_template`,
//! `check_when`, `condition`.

use pyjson::{PyStr, Value, as_text};

use crate::check::only;
use crate::consts::{COND_FORMS, REF_RE, WHEN_PATH_RE, WHOLE_REF_RE};
use crate::error::{Error, Result};
use crate::py::{self, dict_of, get, has, in_list, is_true, searchable, slice_bytes, truthy};

/// Python's recursion limit: a call that would make the stack deeper than this many frames is a `RecursionError`.
pub const RECURSION_LIMIT: usize = 1000;

fn too_deep() -> Error {
    Error::crash("RecursionError", "maximum recursion depth exceeded")
}

/// The caller is module level code: one Python frame is in use when the function is called.
const SHALLOW: usize = 1;

fn within(frames: usize) -> Result<()> {
    if frames > RECURSION_LIMIT {
        Err(too_deep())
    } else {
        Ok(())
    }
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
        Some(v) => as_text(v).map_err(|e| Error::from_dump(&e)),
    }
}

/// `render(value, ctx)` (`:447`) called from module level; see [`render_at`].
///
/// # Errors
/// See [`render_at`].
pub fn render(value: &Value, ctx: &Value) -> Result<Value> {
    render_at(value, ctx, SHALLOW)
}

/// `render(value, ctx)` (`:447`): fills `{{item.x}}` / `{{steps.id.field}}` references in the string leaves.
///
/// One pass, never recursive: text that a reference brings in is never searched for references again. A string
/// that is exactly one reference keeps the value's type (a list stays a list; a missing value is null). Keys are
/// never templated.
///
/// Python's recursion limit is mirrored by counting the Python frames each construct takes, as `pytoml` does:
/// `caller_frames` is the number of frames in use when `render` is called (`1` from module level). `render` takes
/// one frame per level of nesting (a comprehension takes none of its own); a whole reference adds the frames of
/// `copy.deepcopy` (two per level of the copied value, more for a date), a reference inside text adds the frames
/// of `lookup`, `_as_text` and, for a list, dict or date, `json.dumps`. Measured on Python 3.12.3 from module
/// level (a wrapper of four frames): nested lists or dicts render up to 995 levels, and 496 levels are copied
/// as a whole reference.
///
/// # Errors
/// `ValueError` where `str()` or `lookup` raises; `RecursionError` where Python's recursion limit would be hit.
pub fn render_at(value: &Value, ctx: &Value, caller_frames: usize) -> Result<Value> {
    render_frame(value, ctx, caller_frames + 1)
}

/// The most frames `copy.deepcopy(v)` has in use, when it is entered with `entry` frames in use (its own
/// included). Stops counting once the limit is passed.
fn deepcopy_frames(v: &Value, entry: usize) -> usize {
    let mut deepest = entry;
    let mut pending = vec![(v, entry)];
    while let Some((v, e)) = pending.pop() {
        deepest = deepest.max(match v {
            // `_deepcopy_atomic`
            Value::Null | Value::Bool(_) | Value::Int(_) | Value::Float(_) | Value::Str(_) => e + 1,
            // `_reconstruct`, its generator, `deepcopy` of the state bytes, `_deepcopy_atomic`; an aware datetime
            // copies its `timezone` and the `timedelta` in it the same way (measured: 4 and 10 frames)
            Value::Foreign(o) => {
                if o.type_name == "datetime" && is_aware(&o.text) {
                    e + 10
                } else {
                    e + 4
                }
            }
            Value::List(items) => {
                pending.extend(items.iter().map(|x| (x, e + 2)));
                e + 1
            }
            Value::Dict(d) => {
                pending.extend(d.values().map(|x| (x, e + 2)));
                // a key takes `deepcopy` and `_deepcopy_atomic`
                if d.is_empty() { e + 1 } else { e + 3 }
            }
        });
        if deepest > RECURSION_LIMIT {
            break;
        }
    }
    deepest
}

/// A datetime's `isoformat()` ends in an offset.
fn is_aware(iso: &str) -> bool {
    iso.get(19..).is_some_and(|rest| rest.contains(['+', '-']))
}

/// The text leaf of `render` (kept out of `render_frame` so that the recursive function has a small stack frame:
/// the recursion goes a thousand levels deep, and a debug build on a 2 MB thread must survive it).
#[inline(never)]
fn render_text(s: &PyStr, ctx: &Value, frame: usize) -> Result<Value> {
    let hay = searchable(s);
    if let Some(whole) = WHOLE_REF_RE.full(&hay)? {
        let path = whole.group(1).unwrap_or("");
        let found = lookup(ctx, path)?.unwrap_or(&py::NULL);
        within(deepcopy_frames(found, frame + 1))?;
        return Ok(found.clone());
    }
    let matches = REF_RE.finditer(&hay)?;
    if matches.is_empty() {
        return Ok(Value::Str(s.clone()));
    }
    let mut out = PyStr::new();
    let mut last = 0;
    for m in &matches {
        let (start, end) = m.byte_span();
        out.push_py(&slice_bytes(s, last, start));
        let found = lookup(ctx, m.group(1).unwrap_or(""))?;
        // the lambda and `lookup`/`_as_text` take two frames; `json.dumps` of a list or dict five, of a date (which
        // it then refuses) six
        within(
            frame
                + match found {
                    Some(Value::List(_) | Value::Dict(_)) => 5,
                    Some(Value::Foreign(_)) => 6,
                    _ => 2,
                },
        )?;
        out.push_py(&text_of_found(found)?);
        last = end;
    }
    out.push_py(&slice_bytes(s, last, hay.len()));
    Ok(Value::Str(out))
}

/// One `render` frame: `frame` frames are in use, this one included.
fn render_frame(value: &Value, ctx: &Value, frame: usize) -> Result<Value> {
    within(frame)?;
    match value {
        Value::Str(s) => render_text(s, ctx, frame),
        Value::List(items) => {
            let mut out = Vec::with_capacity(items.len());
            for v in items {
                out.push(render_frame(v, ctx, frame + 1)?);
            }
            Ok(Value::List(out))
        }
        Value::Dict(d) => {
            let mut out = pyjson::Dict::with_capacity(d.len());
            for (k, v) in d {
                out.insert(k.clone(), render_frame(v, ctx, frame + 1)?);
            }
            Ok(Value::Dict(out))
        }
        other => Ok(other.clone()),
    }
}

/// `refs_in(value)` (`:464`) called from module level: every reference path in the string leaves, in order (dict
/// keys are not searched).
///
/// # Errors
/// `RecursionError` for nesting deeper than Python allows (995 levels from module level).
pub fn refs_in(value: &Value) -> Result<Vec<String>> {
    refs_in_at(value, SHALLOW)
}

/// [`refs_in`] called with `caller_frames` Python frames in use.
///
/// # Errors
/// `RecursionError` where Python's recursion limit would be hit.
pub fn refs_in_at(value: &Value, caller_frames: usize) -> Result<Vec<String>> {
    let mut out = Vec::new();
    collect_refs(value, &mut out, caller_frames + 1)?;
    Ok(out)
}

#[inline(never)]
fn refs_of_text(s: &PyStr, out: &mut Vec<String>) -> Result<()> {
    let hay = searchable(s);
    for m in REF_RE.finditer(&hay)? {
        out.push(m.group(1).unwrap_or("").to_owned());
    }
    Ok(())
}

fn collect_refs(value: &Value, out: &mut Vec<String>, frame: usize) -> Result<()> {
    within(frame)?;
    match value {
        Value::Str(s) => refs_of_text(s, out)?,
        Value::List(items) => {
            for v in items {
                collect_refs(v, out, frame + 1)?;
            }
        }
        Value::Dict(d) => {
            for v in d.values() {
                collect_refs(v, out, frame + 1)?;
            }
        }
        _ => {}
    }
    Ok(())
}

/// `has_template(value)` (`:474`) called from module level (994 levels).
///
/// # Errors
/// See [`refs_in`].
pub fn has_template(value: &Value) -> Result<bool> {
    has_template_at(value, SHALLOW)
}

/// [`has_template`] called with `caller_frames` Python frames in use (it takes one more for itself).
///
/// # Errors
/// See [`refs_in_at`].
pub fn has_template_at(value: &Value, caller_frames: usize) -> Result<bool> {
    Ok(!refs_in_at(value, caller_frames + 1)?.is_empty())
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

/// Python's `v in container` for a container that did not come through `check_when` (a hand-built condition):
/// a list compares by equality, a str searches for a substring, a dict looks for a key.
fn contains(container: &Value, v: &Value) -> Result<bool> {
    match container {
        Value::List(items) => Ok(in_list(v, items)),
        Value::Str(hay) => match v {
            Value::Str(needle) => Ok(searchable(hay).contains(&*searchable(needle))),
            other => Err(Error::crash(
                "TypeError",
                format!(
                    "'in <string>' requires string as left operand, not {}",
                    other.type_name()
                ),
            )),
        },
        Value::Dict(d) => match py::unhashable(v) {
            Some(e) => Err(e),
            None => Ok(matches!(v, Value::Str(k) if d.get(k).is_some())),
        },
        other => Err(Error::crash(
            "TypeError",
            format!("argument of type '{}' is not iterable", other.type_name()),
        )),
    }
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
        return Err(py::subscript_error(when));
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
    if has(d, "equals") {
        return Ok(py::eq(v, get(d, "equals")));
    }
    if has(d, "in") {
        return contains(get(d, "in"), v);
    }
    if has(d, "not_in") {
        return contains(get(d, "not_in"), v).map(|b| !b);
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
