//! Python object semantics on [`pyjson::Value`]: truthiness, `==`, `repr`, `int()` of a digit string, and the str
//! helpers that cope with a lone surrogate.
//!
//! A [`PyStr`] can hold a lone surrogate; the regex engines take `&str`. [`searchable`] swaps each surrogate for
//! U+E000, which is three UTF-8 bytes as a surrogate is three WTF-8 bytes, so every byte offset into the swapped
//! text is the offset into the original. None of the patterns of `watch_spec.py` treats a surrogate differently
//! from a private-use character (neither is a letter, digit or space), so a match is the same.

use std::borrow::Cow;

use pyjson::{Dict, PyInt, PyStr, Value, float};
use pytext::{chars, tables};

use crate::error::{Error, Result};

/// `None`, for a `dict.get` that finds nothing.
pub static NULL: Value = Value::Null;

/// A dict key.
#[must_use]
pub fn key(s: &str) -> PyStr {
    PyStr::from(s)
}

/// `d.get(k)`: a missing key is `None`.
#[must_use]
pub fn get<'a>(d: &'a Dict, k: &str) -> &'a Value {
    d.get(&key(k)).unwrap_or(&NULL)
}

/// `k in d`.
#[must_use]
pub fn has(d: &Dict, k: &str) -> bool {
    d.contains_key(&key(k))
}

/// `d[k] = v` (an existing key keeps its place).
pub fn set(d: &mut Dict, k: &str, v: Value) {
    d.insert(key(k), v);
}

/// A dict from pairs, in order.
#[must_use]
pub fn obj(pairs: Vec<(&str, Value)>) -> Value {
    let mut d = Dict::new();
    for (k, v) in pairs {
        set(&mut d, k, v);
    }
    Value::Dict(d)
}

/// A str value.
#[must_use]
pub fn text(s: impl Into<String>) -> Value {
    Value::Str(PyStr::from(s.into()))
}

/// A list of str values.
#[must_use]
pub fn str_list<'a>(items: impl IntoIterator<Item = &'a str>) -> Value {
    Value::List(items.into_iter().map(Value::str).collect())
}

/// The dict inside, if it is one.
#[must_use]
pub fn dict_of(v: &Value) -> Option<&Dict> {
    match v {
        Value::Dict(d) => Some(d),
        _ => None,
    }
}

/// `v` is `True`.
#[must_use]
pub fn is_true(v: &Value) -> bool {
    matches!(v, Value::Bool(true))
}

/// `bool(v)`.
#[must_use]
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Int(n) => n.digits() != "0",
        Value::Float(f) => *f != 0.0,
        Value::Str(s) => !s.is_empty(),
        Value::List(l) => !l.is_empty(),
        Value::Dict(d) => !d.is_empty(),
        // a date, time or datetime is always true (a time at midnight too, since Python 3.5)
        Value::Foreign(_) => true,
    }
}

fn as_int(v: &Value) -> Option<PyInt> {
    match v {
        Value::Bool(b) => Some(PyInt::from_i64(i64::from(*b))),
        Value::Int(n) => Some(n.clone()),
        _ => None,
    }
}

/// `int == float` exactly, as Python compares them (not through a lossy conversion).
fn int_equals_float(n: &PyInt, f: f64) -> bool {
    if !f.is_finite() || f.fract() != 0.0 {
        return false;
    }
    if f == 0.0 {
        return n.digits() == "0";
    }
    // Rust prints the exact decimal expansion of a float when given a precision.
    n.is_negative() == (f < 0.0) && n.digits() == format!("{:.0}", f.abs())
}

/// `a == b` with Python's rules: `True == 1`, `1 == 1.0` (exactly), dicts without regard to order.
#[must_use]
pub fn eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Null, Value::Null) => true,
        (Value::Str(x), Value::Str(y)) => x == y,
        (Value::Float(x), Value::Float(y)) => x == y,
        (Value::List(x), Value::List(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| eq(p, q))
        }
        (Value::Dict(x), Value::Dict(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| eq(v, w)))
        }
        (Value::Float(f), other) | (other, Value::Float(f)) => {
            as_int(other).is_some_and(|n| int_equals_float(&n, *f))
        }
        (x, y) => match (as_int(x), as_int(y)) {
            (Some(p), Some(q)) => p == q,
            _ => false,
        },
    }
}

/// `v in items` for a list (`==` against each item).
#[must_use]
pub fn in_list(v: &Value, items: &[Value]) -> bool {
    items.iter().any(|x| eq(v, x))
}

/// `repr(str)`: CPython's `unicode_repr` (quote choice, `\x`, `\u`, `\U` for what `isprintable` refuses).
#[must_use]
pub fn repr_str(s: &PyStr) -> String {
    let cps: Vec<u32> = s.code_points().collect();
    let quote = if cps.contains(&0x27) && !cps.contains(&0x22) {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(cps.len() + 2);
    out.push(quote);
    for cp in cps {
        match cp {
            0x5C => out.push_str("\\\\"),
            0x09 => out.push_str("\\t"),
            0x0A => out.push_str("\\n"),
            0x0D => out.push_str("\\r"),
            _ if cp == u32::from(quote) => {
                out.push('\\');
                out.push(quote);
            }
            0x20..=0x7E => out.push(char::from(u8::try_from(cp).unwrap_or(b'?'))),
            _ if cp <= 0x7F => out.push_str(&format!("\\x{cp:02x}")),
            _ if chars::isprintable(cp) => {
                out.push(char::from_u32(cp).unwrap_or('\u{FFFD}'));
            }
            _ if cp <= 0xFF => out.push_str(&format!("\\x{cp:02x}")),
            _ if cp <= 0xFFFF => out.push_str(&format!("\\u{cp:04x}")),
            _ => out.push_str(&format!("\\U{cp:08x}")),
        }
    }
    out.push(quote);
    out
}

/// `repr(str)` of a `&str`.
#[must_use]
pub fn repr(s: &str) -> String {
    repr_str(&PyStr::from(s))
}

/// `repr(v)` of a JSON-shaped value.
#[must_use]
pub fn repr_value(v: &Value) -> String {
    match v {
        Value::Null => "None".to_owned(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Int(n) => n.to_string(),
        Value::Float(f) => float::repr(*f),
        Value::Str(s) => repr_str(s),
        Value::Foreign(o) => o.repr.clone(),
        Value::List(l) => {
            let items: Vec<String> = l.iter().map(repr_value).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Dict(d) => {
            let items: Vec<String> = d
                .iter()
                .map(|(k, v)| format!("{}: {}", repr_str(k), repr_value(v)))
                .collect();
            format!("{{{}}}", items.join(", "))
        }
    }
}

/// The error of `hash(v)` where `v` is a list or dict (a dict lookup or set insert with it as the key).
#[must_use]
pub fn unhashable(v: &Value) -> Option<Error> {
    match v {
        Value::List(_) | Value::Dict(_) => Some(Error::crash(
            "TypeError",
            format!("unhashable type: '{}'", v.type_name()),
        )),
        _ => None,
    }
}

/// The text with each lone surrogate swapped for U+E000 (see the module docs).
#[must_use]
pub fn searchable(s: &PyStr) -> Cow<'_, str> {
    match s.as_str() {
        Some(t) => Cow::Borrowed(t),
        None => Cow::Owned(
            s.code_points()
                .map(|cp| char::from_u32(cp).unwrap_or('\u{E000}'))
                .collect(),
        ),
    }
}

/// The bytes `start..end` of the WTF-8 text, as a string (the offsets come from [`searchable`]).
#[must_use]
pub fn slice_bytes(s: &PyStr, start: usize, end: usize) -> PyStr {
    if let Some(t) = s.as_str() {
        return PyStr::from(t.get(start..end).unwrap_or(""));
    }
    let mut out = PyStr::new();
    let mut at = 0;
    for cp in s.code_points() {
        let len = match cp {
            0..=0x7F => 1,
            0x80..=0x7FF => 2,
            0x800..=0xFFFF => 3,
            _ => 4,
        };
        if at >= start && at + len <= end {
            out.push_code_point(cp);
        }
        at += len;
    }
    out
}

/// `s.strip()`.
#[must_use]
pub fn strip(s: &PyStr) -> PyStr {
    let hay = searchable(s);
    let left = pytext::strs::lstrip(&hay);
    let start = hay.len() - left.len();
    let end = start + pytext::strs::rstrip(left).len();
    slice_bytes(s, start, end)
}

/// `s[:n]` (code points).
#[must_use]
pub fn head(s: &PyStr, n: usize) -> PyStr {
    let mut out = PyStr::new();
    for cp in s.code_points().take(n) {
        out.push_code_point(cp);
    }
    out
}

/// `"x".join(...)` of strs that may hold a surrogate.
#[must_use]
pub fn join(sep: &str, parts: &[PyStr]) -> PyStr {
    let mut out = PyStr::new();
    for (i, p) in parts.iter().enumerate() {
        if i > 0 {
            out.push_str(sep);
        }
        out.push_py(p);
    }
    out
}

/// The value of a character of Unicode category Nd (`int()` reads any of them), `None` for anything else.
#[must_use]
pub fn decimal_value(c: char) -> Option<u32> {
    let cp = u32::from(c);
    // Every range of the table is a whole number of runs of ten digits 0..9, so the offset in the range decides.
    let range = tables::RE_D
        .iter()
        .find(|&&(first, last)| (first..=last).contains(&cp))?;
    Some((cp - range.0) % 10)
}

/// `int(s)` for a string that passed `s.isdigit()`: `Ok(value)` (saturating), or Python's `ValueError` for a
/// digit that is not decimal (`'²'`).
///
/// # Errors
/// `ValueError: invalid literal for int() with base 10: ...`.
pub fn int_of_digits(s: &str) -> Result<u128> {
    let mut value: u128 = 0;
    for c in s.chars() {
        let Some(d) = decimal_value(c) else {
            return Err(Error::crash(
                "ValueError",
                format!("invalid literal for int() with base 10: {}", repr(s)),
            ));
        };
        value = value.saturating_mul(10).saturating_add(u128::from(d));
    }
    Ok(value)
}

/// `int(s)` for the digits `\d{1,5}` matched (any Nd digits): the value.
///
/// # Errors
/// As [`int_of_digits`].
pub fn int_of(s: &str) -> Result<i64> {
    Ok(i64::try_from(int_of_digits(s)?).unwrap_or(i64::MAX))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn digit_runs_are_whole() {
        for &(first, last) in tables::RE_D {
            assert_eq!((last - first + 1) % 10, 0, "{first:#x}..{last:#x}");
        }
        assert_eq!(decimal_value('\u{663}'), Some(3));
        assert_eq!(decimal_value('\u{ff15}'), Some(5));
        assert_eq!(decimal_value('\u{1d7ff}'), Some(9));
        assert_eq!(decimal_value('\u{b2}'), None);
    }

    #[test]
    fn int_equals_float_is_exact() {
        let big =
            Value::Int(PyInt::from_decimal("9007199254740993").unwrap_or_else(|| unreachable!()));
        assert!(!eq(&big, &Value::Float(9_007_199_254_740_992.0)));
        let e22 = Value::Int(
            PyInt::from_decimal("10000000000000000000000").unwrap_or_else(|| unreachable!()),
        );
        assert!(eq(&e22, &Value::Float(1e22)));
        let e23 = Value::Int(
            PyInt::from_decimal("100000000000000000000000").unwrap_or_else(|| unreachable!()),
        );
        assert!(!eq(&e23, &Value::Float(1e23)));
        assert!(eq(&Value::Bool(true), &Value::Float(1.0)));
        assert!(eq(&Value::int(0), &Value::Float(-0.0)));
    }

    #[test]
    fn reprs() {
        assert_eq!(repr("a'b"), "\"a'b\"");
        assert_eq!(repr("a'b\""), "'a\\'b\"'");
        assert_eq!(
            repr("é\u{a0}\u{200b}\u{1F600}\u{10ffff}\x7f\x01"),
            "'é\\xa0\\u200b\u{1F600}\\U0010ffff\\x7f\\x01'"
        );
        assert_eq!(repr_value(&Value::Float(1e22)), "1e+22");
    }
}
