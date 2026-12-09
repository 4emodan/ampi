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
///
/// `Clone`, `PartialEq` and `Debug` are written by hand without recursion (as `Drop` is), so that a document
/// nested as deeply as [`crate::loads`] accepts can be cloned, compared and printed on a small thread stack.
/// `Debug` prints what `#[derive(Debug)]` would (also with `{:#?}`); `PartialEq` follows Python's `==` for
/// dicts (the order of keys does not matter) and IEEE `==` for floats (NaN is not equal to itself).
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
    /// A Python object that is none of the above and that `json.dumps` refuses (a `datetime.date`, `time` or
    /// `datetime` from `tomllib`): not a dict, list, str or number; hashable; equal to an object of the same type
    /// and text.
    Foreign(Foreign),
}

/// A Python object that has no JSON form: its class name, a text that tells two apart and its `repr`.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Foreign {
    /// `type(obj).__name__`: `datetime`, `date` or `time`.
    pub type_name: &'static str,
    /// What identifies the value (`obj.isoformat()`).
    pub text: String,
    /// `repr(obj)`: `datetime.date(1979, 5, 27)`.
    pub repr: String,
}

/// A container being copied by `Value::clone`, with the children still to do.
enum CloneFrame<'a> {
    List {
        rest: std::slice::Iter<'a, Value>,
        out: Vec<Value>,
    },
    Dict {
        rest: indexmap::map::Iter<'a, PyStr, Value>,
        out: Dict,
        key: Option<PyStr>,
    },
}

/// What the top frame wants next.
enum CloneNext<'a> {
    Child(&'a Value),
    Finished,
}

impl Clone for Value {
    fn clone(&self) -> Self {
        // enters a value: a leaf is a finished copy, a container pushes a frame
        fn enter<'a>(v: &'a Value, stack: &mut Vec<CloneFrame<'a>>) -> Option<Value> {
            match v {
                Value::Null => Some(Value::Null),
                Value::Bool(b) => Some(Value::Bool(*b)),
                Value::Int(i) => Some(Value::Int(i.clone())),
                Value::Float(f) => Some(Value::Float(*f)),
                Value::Foreign(o) => Some(Value::Foreign(o.clone())),
                Value::Str(s) => Some(Value::Str(s.clone())),
                Value::List(items) => {
                    stack.push(CloneFrame::List {
                        rest: items.iter(),
                        out: Vec::with_capacity(items.len()),
                    });
                    None
                }
                Value::Dict(map) => {
                    stack.push(CloneFrame::Dict {
                        rest: map.iter(),
                        out: Dict::with_capacity(map.len()),
                        key: None,
                    });
                    None
                }
            }
        }
        let mut stack: Vec<CloneFrame<'_>> = Vec::new();
        let mut done = enter(self, &mut stack);
        loop {
            if let Some(v) = done.take() {
                match stack.last_mut() {
                    None => return v,
                    Some(CloneFrame::List { out, .. }) => out.push(v),
                    Some(CloneFrame::Dict { out, key, .. }) => {
                        if let Some(k) = key.take() {
                            out.insert(k, v);
                        }
                    }
                }
            }
            let next = match stack.last_mut() {
                None => return Value::Null,
                Some(CloneFrame::List { rest, .. }) => {
                    rest.next().map_or(CloneNext::Finished, CloneNext::Child)
                }
                Some(CloneFrame::Dict { rest, key, .. }) => match rest.next() {
                    Some((k, v)) => {
                        *key = Some(k.clone());
                        CloneNext::Child(v)
                    }
                    None => CloneNext::Finished,
                },
            };
            match next {
                CloneNext::Child(child) => done = enter(child, &mut stack),
                CloneNext::Finished => {
                    done = match stack.pop() {
                        Some(CloneFrame::List { out, .. }) => Some(Value::List(out)),
                        Some(CloneFrame::Dict { out, .. }) => Some(Value::Dict(out)),
                        None => return Value::Null,
                    };
                }
            }
        }
    }
}

impl PartialEq for Value {
    fn eq(&self, other: &Self) -> bool {
        let mut pending: Vec<(&Value, &Value)> = vec![(self, other)];
        while let Some((a, b)) = pending.pop() {
            match (a, b) {
                (Value::Null, Value::Null) => {}
                (Value::Bool(x), Value::Bool(y)) if x == y => {}
                (Value::Int(x), Value::Int(y)) if x == y => {}
                (Value::Float(x), Value::Float(y)) if x == y => {}
                (Value::Foreign(x), Value::Foreign(y)) if x == y => {}
                (Value::Str(x), Value::Str(y)) if x == y => {}
                (Value::List(x), Value::List(y)) if x.len() == y.len() => {
                    pending.extend(x.iter().zip(y))
                }
                (Value::Dict(x), Value::Dict(y)) if x.len() == y.len() => {
                    for (k, v) in x {
                        match y.get(k) {
                            Some(w) => pending.push((v, w)),
                            None => return false,
                        }
                    }
                }
                _ => return false,
            }
        }
        true
    }
}

/// One step of printing a value without recursion: text to write, or a value to expand at an indent level.
enum Print<'a> {
    Text(String),
    Value(&'a Value, usize),
}

impl fmt::Debug for Value {
    /// The text `#[derive(Debug)]` gives (`Int(PyInt { .. })`, `List([..])`, `Dict({..})`), also pretty-printed
    /// with `{:#?}`, written with an explicit stack.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let pretty = f.alternate();
        let pad = |level: usize| {
            if pretty {
                "    ".repeat(level)
            } else {
                String::new()
            }
        };
        // a leaf's own Debug text, with its lines moved to the indent level
        let leaf = |text: String, level: usize| text.replace('\n', &format!("\n{}", pad(level)));
        // `Name(` <inner> `)`: on one line, or the inner part on lines of its own
        let open = |name: &str| {
            if pretty {
                format!("{name}(\n")
            } else {
                format!("{name}(")
            }
        };
        let close = |level: usize| {
            if pretty {
                format!(",\n{})", pad(level))
            } else {
                ")".to_owned()
            }
        };
        let mut out = String::new();
        let mut work: Vec<Print<'_>> = vec![Print::Value(self, 0)];
        while let Some(step) = work.pop() {
            let (v, level) = match step {
                Print::Text(t) => {
                    out.push_str(&t);
                    continue;
                }
                Print::Value(v, level) => (v, level),
            };
            // pushed in reverse: the work stack pops the last pushed first
            match v {
                Value::Null => out.push_str("Null"),
                Value::Bool(b) => {
                    out.push_str(&format!(
                        "{}{}{b}{}",
                        open("Bool"),
                        pad(level + 1),
                        close(level)
                    ));
                }
                Value::Int(i) => {
                    let text = leaf(
                        if pretty {
                            format!("{i:#?}")
                        } else {
                            format!("{i:?}")
                        },
                        level + 1,
                    );
                    out.push_str(&format!(
                        "{}{}{text}{}",
                        open("Int"),
                        pad(level + 1),
                        close(level)
                    ));
                }
                Value::Float(x) => {
                    out.push_str(&format!(
                        "{}{}{x:?}{}",
                        open("Float"),
                        pad(level + 1),
                        close(level)
                    ));
                }
                Value::Foreign(o) => {
                    out.push_str(&format!(
                        "{}{}{o:?}{}",
                        open("Foreign"),
                        pad(level + 1),
                        close(level)
                    ));
                }
                Value::Str(s) => {
                    out.push_str(&format!(
                        "{}{}{s:?}{}",
                        open("Str"),
                        pad(level + 1),
                        close(level)
                    ));
                }
                Value::List(items) => {
                    out.push_str(&open("List"));
                    out.push_str(&pad(level + 1));
                    if items.is_empty() {
                        out.push_str("[]");
                        out.push_str(&close(level));
                    } else {
                        out.push_str(if pretty { "[\n" } else { "[" });
                        work.push(Print::Text(format!(
                            "{}]{}",
                            if pretty {
                                pad(level + 1)
                            } else {
                                String::new()
                            },
                            close(level)
                        )));
                        for (n, item) in items.iter().enumerate().rev() {
                            work.push(Print::Text(if pretty {
                                ",\n".to_owned()
                            } else if n + 1 < items.len() {
                                ", ".to_owned()
                            } else {
                                String::new()
                            }));
                            work.push(Print::Value(item, level + 2));
                            work.push(Print::Text(pad(level + 2)));
                        }
                    }
                }
                Value::Dict(map) => {
                    out.push_str(&open("Dict"));
                    out.push_str(&pad(level + 1));
                    if map.is_empty() {
                        out.push_str("{}");
                        out.push_str(&close(level));
                    } else {
                        out.push_str(if pretty { "{\n" } else { "{" });
                        work.push(Print::Text(format!(
                            "{}}}{}",
                            if pretty {
                                pad(level + 1)
                            } else {
                                String::new()
                            },
                            close(level)
                        )));
                        for (n, (k, item)) in map.iter().enumerate().rev() {
                            work.push(Print::Text(if pretty {
                                ",\n".to_owned()
                            } else if n + 1 < map.len() {
                                ", ".to_owned()
                            } else {
                                String::new()
                            }));
                            work.push(Print::Value(item, level + 2));
                            work.push(Print::Text(format!("{}{k:?}: ", pad(level + 2))));
                        }
                    }
                }
            }
        }
        f.write_str(&out)
    }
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
            Value::Foreign(o) => o.type_name,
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
