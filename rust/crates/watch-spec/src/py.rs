//! Python object semantics on [`pyjson::Value`]: truthiness, `==`, `repr`, `int()` of a digit string, and the str
//! helpers that cope with a lone surrogate.
//!
//! A [`PyStr`] can hold a lone surrogate; the regex engines take `&str`. [`searchable`] swaps each surrogate for
//! U+E000, which is three UTF-8 bytes as a surrogate is three WTF-8 bytes, so every byte offset into the swapped
//! text is the offset into the original. None of the patterns of `watch_spec.py` treats a surrogate differently
//! from a private-use character (neither is a letter, digit or space), so a match is the same.

use std::borrow::Cow;

use pyjson::{Dict, Foreign, PyInt, PyStr, Value, float};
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

/// `a == b` with Python's rules: `True == 1`, `1 == 1.0` (exactly), dicts without regard to order, aware
/// datetimes by the instant they name. Written with a work list, so a value nested as deeply as `json.loads`
/// accepts (Python compares it too) cannot exhaust the stack.
///
/// A NaN compares unequal to itself even inside a container; Python's `x is y` shortcut for the same object
/// would make `[nan] == [nan]` true when both lists hold one `nan` object. Values here are trees (no shared
/// objects), so this errs towards "not equal", which fails closed for a condition or a route.
#[must_use]
pub fn eq(a: &Value, b: &Value) -> bool {
    let mut pending: Vec<(&Value, &Value)> = vec![(a, b)];
    while let Some((a, b)) = pending.pop() {
        match (a, b) {
            (Value::Null, Value::Null) => {}
            (Value::Str(x), Value::Str(y)) => {
                if x != y {
                    return false;
                }
            }
            (Value::Float(x), Value::Float(y)) => {
                if x != y {
                    return false;
                }
            }
            (Value::List(x), Value::List(y)) => {
                if x.len() != y.len() {
                    return false;
                }
                pending.extend(x.iter().zip(y));
            }
            (Value::Dict(x), Value::Dict(y)) => {
                if x.len() != y.len() {
                    return false;
                }
                for (k, v) in x {
                    match y.get(k) {
                        Some(w) => pending.push((v, w)),
                        None => return false,
                    }
                }
            }
            (Value::Foreign(x), Value::Foreign(y)) => {
                if !foreign_eq(x, y) {
                    return false;
                }
            }
            (Value::Float(f), other) | (other, Value::Float(f)) => {
                if !as_int(other).is_some_and(|n| int_equals_float(&n, *f)) {
                    return false;
                }
            }
            (x, y) => match (as_int(x), as_int(y)) {
                (Some(p), Some(q)) if p == q => {}
                _ => return false,
            },
        }
    }
    true
}

/// `date == date`, `time == time`, `datetime == datetime` as Python compares them. A `datetime` is not equal to
/// a plain `date`; a naive and an aware datetime are never equal; two aware ones are equal when they name the
/// same instant (`+01:00` and `+00:00` an hour apart).
fn foreign_eq(x: &Foreign, y: &Foreign) -> bool {
    if x.type_name != y.type_name {
        return false;
    }
    if x.type_name == "datetime" {
        return match (instant(&x.text), instant(&y.text)) {
            (Some(p), Some(q)) => p == q,
            _ => x.text == y.text,
        };
    }
    x.text == y.text
}

/// What a datetime's `isoformat()` names: `(Some(microseconds since the epoch as UTC), true)` for an aware one,
/// the local microseconds for a naive one. `None` for text that is not an ISO datetime.
fn instant(text: &str) -> Option<(i128, bool)> {
    let b = text.as_bytes();
    let num = |from: usize, len: usize| -> Option<i128> {
        let digits = b.get(from..from + len)?;
        digits.iter().all(u8::is_ascii_digit).then(|| {
            digits
                .iter()
                .fold(0i128, |n, d| n * 10 + i128::from(d - b'0'))
        })
    };
    let (year, month, day) = (num(0, 4)?, num(5, 2)?, num(8, 2)?);
    let (hour, minute, second) = (num(11, 2)?, num(14, 2)?, num(17, 2)?);
    let mut at = 19;
    let mut micros = 0i128;
    if b.get(at) == Some(&b'.') {
        let digits = text
            .get(at + 1..)?
            .bytes()
            .take_while(u8::is_ascii_digit)
            .count();
        micros =
            num(at + 1, digits)? * 10i128.pow(u32::try_from(6usize.checked_sub(digits)?).ok()?);
        at += 1 + digits;
    }
    // days since 1970-01-01 of a proleptic Gregorian date
    let (y, m) = if month <= 2 {
        (year - 1, month + 9)
    } else {
        (year, month - 3)
    };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * m + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    let local = ((days * 24 + hour) * 60 + minute) * 60 + second;
    let local = local * 1_000_000 + micros;
    match b.get(at) {
        None => Some((local, false)),
        Some(&sign @ (b'+' | b'-')) => {
            let (oh, om) = (num(at + 1, 2)?, num(at + 4, 2)?);
            let mut offset = (oh * 60 + om) * 60;
            if b.get(at + 6) == Some(&b':') {
                offset += num(at + 7, 2)?;
            }
            let offset = if sign == b'-' { -offset } else { offset };
            Some((local - offset * 1_000_000, true))
        }
        Some(_) => None,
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

/// `repr(v)` of a JSON-shaped value (a work list, not recursion: Python's C `repr` handles the depth
/// `json.loads` allows).
#[must_use]
pub fn repr_value(v: &Value) -> String {
    enum Work<'a> {
        Text(String),
        Val(&'a Value),
    }
    let mut out = String::new();
    let mut work = vec![Work::Val(v)];
    while let Some(item) = work.pop() {
        let v = match item {
            Work::Text(s) => {
                out.push_str(&s);
                continue;
            }
            Work::Val(v) => v,
        };
        match v {
            Value::Null => out.push_str("None"),
            Value::Bool(true) => out.push_str("True"),
            Value::Bool(false) => out.push_str("False"),
            Value::Int(n) => out.push_str(&n.to_string()),
            Value::Float(f) => out.push_str(&float::repr(*f)),
            Value::Str(s) => out.push_str(&repr_str(s)),
            Value::Foreign(o) => out.push_str(&o.repr),
            Value::List(l) => {
                out.push('[');
                work.push(Work::Text("]".to_owned()));
                for (i, x) in l.iter().enumerate().rev() {
                    work.push(Work::Val(x));
                    if i > 0 {
                        work.push(Work::Text(", ".to_owned()));
                    }
                }
            }
            Value::Dict(d) => {
                out.push('{');
                work.push(Work::Text("}".to_owned()));
                for (i, (k, x)) in d.iter().enumerate().rev() {
                    work.push(Work::Val(x));
                    work.push(Work::Text(format!("{}: ", repr_str(k))));
                    if i > 0 {
                        work.push(Work::Text(", ".to_owned()));
                    }
                }
            }
        }
    }
    out
}

/// `str(v)` (what an f-string or `str.join` shows): the text itself for a str, `repr` for anything else except a
/// datetime, which `str()` writes with a space instead of the `T`.
#[must_use]
pub fn str_of(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        Value::Foreign(o) if o.type_name == "datetime" => o.text.replacen('T', " ", 1),
        Value::Foreign(o) => o.text.clone(),
        other => repr_value(other),
    }
}

/// `TypeError` of `obj[key]` with a str key on something that is not a dict.
#[must_use]
pub fn subscript_error(v: &Value) -> Error {
    Error::crash(
        "TypeError",
        match v {
            Value::List(_) => "list indices must be integers or slices, not str".to_owned(),
            Value::Str(_) => "string indices must be integers, not 'str'".to_owned(),
            other => format!("'{}' object is not subscriptable", other.type_name()),
        },
    )
}

/// `AttributeError` of `obj.name` where `obj` has no such attribute.
#[must_use]
pub fn attribute_error(v: &Value, name: &str) -> Error {
    Error::crash(
        "AttributeError",
        format!("'{}' object has no attribute '{name}'", v.type_name()),
    )
}

/// `TypeError` of iterating something that cannot be iterated.
#[must_use]
pub fn not_iterable(v: &Value) -> Error {
    Error::crash(
        "TypeError",
        format!("'{}' object is not iterable", v.type_name()),
    )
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
            let pushed = out.push_code_point(cp);
            debug_assert!(pushed, "a decoded or copied code point is at most U+10FFFF");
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
        let pushed = out.push_code_point(cp);
        debug_assert!(pushed, "a decoded or copied code point is at most U+10FFFF");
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
