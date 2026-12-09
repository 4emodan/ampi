//! The objects `tomllib.loads` builds: `dict` (insertion ordered), `list`, `str`, `int`, `float`, `bool` and the
//! `datetime` family.

use std::collections::HashMap;

use pyjson::{Dict, PyInt, PyStr};

use crate::datetime::Datetime;

/// A Python `dict` with `str` keys: insertion order, set-in-place for an existing key.
#[derive(Debug, Default)]
pub struct Table {
    entries: Vec<(String, Value)>,
    index: HashMap<String, usize>,
}

impl Table {
    /// An empty table.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// `len(d)`.
    #[must_use]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// `not d`.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// `key in d`.
    #[must_use]
    pub fn contains_key(&self, key: &str) -> bool {
        self.index.contains_key(key)
    }

    /// `d.get(key)`.
    #[must_use]
    pub fn get(&self, key: &str) -> Option<&Value> {
        self.index
            .get(key)
            .and_then(|i| self.entries.get(*i))
            .map(|e| &e.1)
    }

    /// The value of `key`, to change it.
    pub fn get_mut(&mut self, key: &str) -> Option<&mut Value> {
        let i = *self.index.get(key)?;
        self.entries.get_mut(i).map(|e| &mut e.1)
    }

    /// `d[key] = value`: a new key goes last, an existing one keeps its place.
    pub fn insert(&mut self, key: &str, value: Value) {
        if let Some(i) = self.index.get(key).copied()
            && let Some(entry) = self.entries.get_mut(i)
        {
            entry.1 = value;
            return;
        }
        self.index.insert(key.to_owned(), self.entries.len());
        self.entries.push((key.to_owned(), value));
    }

    /// The items in insertion order.
    pub fn iter(&self) -> impl Iterator<Item = (&str, &Value)> {
        self.entries.iter().map(|(k, v)| (k.as_str(), v))
    }

    fn take_values(&mut self, out: &mut Vec<Value>) {
        self.index.clear();
        out.extend(std::mem::take(&mut self.entries).into_iter().map(|e| e.1));
    }
}

/// What `tomllib.loads` returns, as Python objects.
#[derive(Debug)]
pub enum Value {
    /// `str`.
    Str(String),
    /// An exact `int`.
    Int(PyInt),
    /// `float` (also `inf` and `nan`).
    Float(f64),
    /// `bool`.
    Bool(bool),
    /// `datetime.date`, `datetime.time` or `datetime.datetime`.
    Datetime(Datetime),
    /// `list`.
    Array(Vec<Value>),
    /// `dict`.
    Table(Table),
}

impl Drop for Value {
    /// Frees nested containers without recursion: `[a.a.a.a ...]` with a hundred thousand parts nests as deep.
    fn drop(&mut self) {
        fn take_children(v: &mut Value, out: &mut Vec<Value>) {
            match v {
                Value::Array(items) => out.append(items),
                Value::Table(t) => t.take_values(out),
                _ => {}
            }
        }
        let mut pending = Vec::new();
        take_children(self, &mut pending);
        while let Some(mut v) = pending.pop() {
            take_children(&mut v, &mut pending);
        }
    }
}

/// A container being converted, with the children still to do.
enum Frame<'a> {
    Array {
        rest: std::slice::Iter<'a, Value>,
        out: Vec<pyjson::Value>,
    },
    Table {
        rest: std::slice::Iter<'a, (String, Value)>,
        key: Option<&'a str>,
        out: Dict,
    },
}

impl Value {
    /// `type(v).__name__`.
    #[must_use]
    pub fn type_name(&self) -> &'static str {
        match self {
            Value::Str(_) => "str",
            Value::Int(_) => "int",
            Value::Float(_) => "float",
            Value::Bool(_) => "bool",
            Value::Datetime(Datetime::Date(_)) => "date",
            Value::Datetime(Datetime::Time(_)) => "time",
            Value::Datetime(_) => "datetime",
            Value::Array(_) => "list",
            Value::Table(_) => "dict",
        }
    }

    /// The value as a [`pyjson::Value`], the way the rest of Ampi's Rust port holds JSON-shaped data.
    ///
    /// A date, time or datetime has no JSON form (`json.dumps` refuses a `datetime`): it becomes a
    /// [`pyjson::Value::Foreign`] with the class name and the `isoformat()` text, which is not a table, list, str or
    /// number to any check and which `pyjson::dumps` refuses with Python's `TypeError`.
    ///
    /// Written with an explicit stack: a table can be nested as deep as a dotted header is long.
    #[must_use]
    pub fn to_json(&self) -> pyjson::Value {
        fn enter<'a>(v: &'a Value, stack: &mut Vec<Frame<'a>>) -> Option<pyjson::Value> {
            Some(match v {
                Value::Str(s) => pyjson::Value::str(s),
                Value::Int(n) => pyjson::Value::Int(n.clone()),
                Value::Float(f) => pyjson::Value::Float(*f),
                Value::Bool(b) => pyjson::Value::Bool(*b),
                Value::Datetime(d) => pyjson::Value::Foreign(pyjson::Foreign {
                    type_name: d.type_name(),
                    text: d.isoformat(),
                    repr: d.py_repr(),
                }),
                Value::Array(items) => {
                    stack.push(Frame::Array {
                        rest: items.iter(),
                        out: Vec::with_capacity(items.len()),
                    });
                    return None;
                }
                Value::Table(t) => {
                    stack.push(Frame::Table {
                        rest: t.entries.iter(),
                        key: None,
                        out: Dict::with_capacity(t.len()),
                    });
                    return None;
                }
            })
        }
        let mut stack: Vec<Frame<'_>> = Vec::new();
        let mut done = enter(self, &mut stack);
        loop {
            if let Some(v) = done.take() {
                match stack.last_mut() {
                    None => return v,
                    Some(Frame::Array { out, .. }) => out.push(v),
                    Some(Frame::Table { out, key, .. }) => {
                        if let Some(k) = key.take() {
                            out.insert(PyStr::from(k), v);
                        }
                    }
                }
            }
            let child = match stack.last_mut() {
                None => return pyjson::Value::Null,
                Some(Frame::Array { rest, .. }) => rest.next(),
                Some(Frame::Table { rest, key, .. }) => rest.next().map(|(k, v)| {
                    *key = Some(k.as_str());
                    v
                }),
            };
            match child {
                Some(c) => done = enter(c, &mut stack),
                None => {
                    done = match stack.pop() {
                        Some(Frame::Array { out, .. }) => Some(pyjson::Value::List(out)),
                        Some(Frame::Table { out, .. }) => Some(pyjson::Value::Dict(out)),
                        None => return pyjson::Value::Null,
                    };
                }
            }
        }
    }
}
