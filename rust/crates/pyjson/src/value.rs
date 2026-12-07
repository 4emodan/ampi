//! The value type: what `json.loads` returns.

use std::fmt;

use indexmap::IndexMap;

use crate::pystr::PyStr;

/// `sys.int_info.default_max_str_digits` of Python 3.12: the most decimal digits `int(text)` and `str(int)` handle.
pub const MAX_INT_DIGITS: usize = 4300;

/// A Python `dict` with `str` keys: insertion order kept; setting an existing key keeps its place and replaces
/// the value (the rule of `dict(pairs)`, which is how `json.loads` builds objects: the last duplicate wins, at
/// the position of the first).
pub type Dict = IndexMap<PyStr, Value>;

/// An exact Python `int`: a sign and decimal digits. Arithmetic is not provided; ints are carried, compared as
/// text, converted and printed.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct PyInt {
    negative: bool,
    /// ASCII digits without a leading zero ("0" for zero).
    digits: String,
}

impl PyInt {
    /// From an `i64`.
    #[must_use]
    pub fn from_i64(v: i64) -> Self {
        Self {
            negative: v < 0,
            digits: v.unsigned_abs().to_string(),
        }
    }

    /// From the text `-?(0|[1-9][0-9]*)` (what a JSON integer is); `-0` is zero. `None` for anything else.
    #[must_use]
    pub fn from_decimal(text: &str) -> Option<Self> {
        let (negative, digits) = match text.strip_prefix('-') {
            Some(rest) => (true, rest),
            None => (false, text),
        };
        let first = digits.bytes().next()?;
        let well_formed =
            digits.bytes().all(|b| b.is_ascii_digit()) && (first != b'0' || digits.len() == 1);
        if !well_formed {
            return None;
        }
        Some(Self {
            negative: negative && digits != "0",
            digits: digits.to_owned(),
        })
    }

    /// The decimal digits without sign.
    #[must_use]
    pub fn digits(&self) -> &str {
        &self.digits
    }

    /// Whether it is below zero.
    #[must_use]
    pub fn is_negative(&self) -> bool {
        self.negative
    }

    /// The value as `i64`, if it fits.
    #[must_use]
    pub fn to_i64(&self) -> Option<i64> {
        self.to_string().parse().ok()
    }

    /// The value as `u64`, if it fits.
    #[must_use]
    pub fn to_u64(&self) -> Option<u64> {
        self.to_string().parse().ok()
    }

    /// `float(int)`, correctly rounded; `None` where Python raises `OverflowError` (above about 1.8e308).
    #[must_use]
    pub fn to_f64(&self) -> Option<f64> {
        self.to_string()
            .parse::<f64>()
            .ok()
            .filter(|f| f.is_finite())
    }
}

impl fmt::Display for PyInt {
    /// The digits with a `-` for a negative number. (Python's `str(int)` refuses more than
    /// [`MAX_INT_DIGITS`] digits; [`crate::dumps`] and [`crate::as_text`] enforce that, this does not.)
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.negative {
            f.write_str("-")?;
        }
        f.write_str(&self.digits)
    }
}

/// A JSON value as Python holds it after `json.loads`.
#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    /// `None`
    Null,
    /// `True` / `False`
    Bool(bool),
    /// An exact `int`.
    Int(PyInt),
    /// A `float` (may be NaN or infinite: `NaN`, `Infinity` and `1e400` are accepted).
    Float(f64),
    /// A `str`.
    Str(PyStr),
    /// A `list`.
    List(Vec<Value>),
    /// A `dict`.
    Dict(Dict),
}

impl Drop for Value {
    /// Frees nested containers without recursion: a document nested 9,997 levels deep (what `loads` accepts) would
    /// otherwise overflow a 2 MB thread stack when it is dropped. (As a consequence a `Value` cannot be taken apart
    /// by moving out of it; match on a reference, or `std::mem::take` the container.)
    fn drop(&mut self) {
        fn take_children(v: &mut Value, out: &mut Vec<Value>) {
            match v {
                Value::List(items) => out.append(items),
                Value::Dict(map) => out.extend(std::mem::take(map).into_values()),
                _ => {}
            }
        }
        let mut pending: Vec<Value> = Vec::new();
        take_children(self, &mut pending);
        while let Some(mut v) = pending.pop() {
            take_children(&mut v, &mut pending);
        }
    }
}

impl Value {
    /// `type(v).__name__`.
    #[must_use]
    pub fn type_name(&self) -> &'static str {
        match self {
            Value::Null => "NoneType",
            Value::Bool(_) => "bool",
            Value::Int(_) => "int",
            Value::Float(_) => "float",
            Value::Str(_) => "str",
            Value::List(_) => "list",
            Value::Dict(_) => "dict",
        }
    }

    /// A `str` value from text.
    #[must_use]
    pub fn str(s: &str) -> Value {
        Value::Str(PyStr::from(s))
    }

    /// An `int` value from an `i64`.
    #[must_use]
    pub fn int(v: i64) -> Value {
        Value::Int(PyInt::from_i64(v))
    }
}
