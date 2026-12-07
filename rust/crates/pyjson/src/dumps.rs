//! `json.dumps`, for the options Ampi's writers use (`sort_keys`, `ensure_ascii`) and the ones that cost nothing
//! more (`separators`, `indent`, `allow_nan`). Written without recursion.

use crate::error::DumpError;
use crate::float;
use crate::loads::MAX_DEPTH;
use crate::pystr::PyStr;
use crate::value::{MAX_INT_DIGITS, PyInt, Value};

/// How deep `json.dumps(..., indent=n)` may nest. With `indent` Python uses its pure-Python encoder (the C
/// encoder only serves `indent=None`), which spends a generator frame per level and so hits `RecursionError`
/// (recursion limit 1,000) near depth 1,000: measured on Python 3.12 called from a shallow stack, 995 levels of
/// lists or dicts encode and 996 fail. In the bridge the real limit is lower by however deep its call stack
/// already is, which cannot be reproduced; this is the most Python allows. Without `indent` the limit is
/// [`MAX_DEPTH`].
pub const MAX_DEPTH_INDENT: usize = 995;

/// The keyword arguments of `json.dumps`. `Default` is `json.dumps(v)`: `ensure_ascii=True`, separators
/// `", "` and `": "`, insertion order, NaN and Infinity written.
#[derive(Debug, Clone)]
pub struct DumpOptions {
    /// `ensure_ascii`: write everything above U+007E (and DEL) as `\uXXXX`, astral characters as surrogate pairs.
    pub ensure_ascii: bool,
    /// `sort_keys`: order object keys by code point.
    pub sort_keys: bool,
    /// `indent`: a number of spaces; with it the default item separator is `,` (as Python), and every item is on
    /// its own line.
    pub indent: Option<usize>,
    /// `separators=(item, key)`; `None` is `(", ", ": ")`, or `(",", ": ")` when `indent` is set.
    pub separators: Option<(String, String)>,
    /// `allow_nan`: `NaN`, `Infinity`, `-Infinity` instead of an error.
    pub allow_nan: bool,
}

impl Default for DumpOptions {
    fn default() -> Self {
        Self {
            ensure_ascii: true,
            sort_keys: false,
            indent: None,
            separators: None,
            allow_nan: true,
        }
    }
}

impl DumpOptions {
    /// `json.dumps(v, ensure_ascii=False)`.
    #[must_use]
    pub fn no_ascii() -> Self {
        Self {
            ensure_ascii: false,
            ..Self::default()
        }
    }

    /// `json.dumps(v, sort_keys=True)`.
    #[must_use]
    pub fn sorted() -> Self {
        Self {
            sort_keys: true,
            ..Self::default()
        }
    }
}

/// `json.dumps(value, ...)` as a `String`.
///
/// # Errors
/// [`DumpError::LoneSurrogate`] if the text holds a lone surrogate (only possible with `ensure_ascii` off; see
/// [`dumps_py`]), and the errors of [`dumps_py`].
pub fn dumps(value: &Value, opts: &DumpOptions) -> Result<String, DumpError> {
    dumps_py(value, opts)?
        .into_string()
        .ok_or(DumpError::LoneSurrogate)
}

/// `json.dumps(value, ...)` as the Python `str` it is (which may hold a lone surrogate).
///
/// # Errors
/// [`DumpError::NonFiniteFloat`], [`DumpError::IntDigits`] (an int of more than 4300 digits),
/// [`DumpError::Recursion`].
pub fn dumps_py(value: &Value, opts: &DumpOptions) -> Result<PyStr, DumpError> {
    let (item_sep, key_sep) = match &opts.separators {
        Some((i, k)) => (i.as_str(), k.as_str()),
        None if opts.indent.is_some() => (",", ": "),
        None => (", ", ": "),
    };
    let mut w = Writer {
        out: PyStr::new(),
        opts,
        item_sep,
        key_sep,
        max_depth: if opts.indent.is_some() {
            MAX_DEPTH_INDENT
        } else {
            MAX_DEPTH
        },
    };
    w.write(value)?;
    Ok(w.out)
}

enum Frame<'v> {
    List(std::slice::Iter<'v, Value>),
    Dict(std::vec::IntoIter<(&'v PyStr, &'v Value)>),
}

struct Writer<'o> {
    out: PyStr,
    opts: &'o DumpOptions,
    item_sep: &'o str,
    key_sep: &'o str,
    max_depth: usize,
}

impl Writer<'_> {
    fn newline(&mut self, level: usize) {
        if let Some(n) = self.opts.indent {
            self.out.push_str("\n");
            self.out.push_str(&" ".repeat(n * level));
        }
    }

    fn write<'v>(&mut self, root: &'v Value) -> Result<(), DumpError> {
        let mut stack: Vec<Frame<'v>> = Vec::new();
        let mut cur: &'v Value = root;
        // true right after an opening bracket: no separator before the first item
        let mut first;
        loop {
            match cur {
                Value::List(items) if !items.is_empty() => {
                    if stack.len() >= self.max_depth {
                        return Err(DumpError::Recursion);
                    }
                    self.out.push_str("[");
                    stack.push(Frame::List(items.iter()));
                    first = true;
                }
                Value::Dict(map) if !map.is_empty() => {
                    if stack.len() >= self.max_depth {
                        return Err(DumpError::Recursion);
                    }
                    let mut entries: Vec<(&PyStr, &Value)> = map.iter().collect();
                    if self.opts.sort_keys {
                        entries.sort_by(|a, b| a.0.cmp(b.0));
                    }
                    self.out.push_str("{");
                    stack.push(Frame::Dict(entries.into_iter()));
                    first = true;
                }
                // the pure-Python encoder (used with `indent`) spends a frame on an empty container too
                Value::List(_) | Value::Dict(_)
                    if self.opts.indent.is_some() && stack.len() >= self.max_depth =>
                {
                    return Err(DumpError::Recursion);
                }
                other => {
                    self.scalar(other)?;
                    first = false;
                }
            }
            // the next item of the innermost container, closing the containers that are finished
            loop {
                let level = stack.len();
                let Some(top) = stack.last_mut() else {
                    return Ok(());
                };
                let (item, close) = match top {
                    Frame::List(it) => (it.next().map(|v| (None, v)), "]"),
                    Frame::Dict(it) => (it.next().map(|(k, v)| (Some(k), v)), "}"),
                };
                match item {
                    Some((key, v)) => {
                        if !first {
                            self.out.push_str(self.item_sep);
                        }
                        self.newline(level);
                        if let Some(k) = key {
                            self.string(k);
                            self.out.push_str(self.key_sep);
                        }
                        cur = v;
                        break;
                    }
                    None => {
                        stack.pop();
                        self.newline(level - 1);
                        self.out.push_str(close);
                        first = false;
                    }
                }
            }
        }
    }
    fn scalar(&mut self, v: &Value) -> Result<(), DumpError> {
        match v {
            Value::Null => self.out.push_str("null"),
            Value::Bool(true) => self.out.push_str("true"),
            Value::Bool(false) => self.out.push_str("false"),
            Value::Int(n) => self.int(n)?,
            Value::Float(f) => self.float(*f)?,
            Value::Str(s) => self.string(s),
            Value::List(_) => self.out.push_str("[]"),
            Value::Dict(_) => self.out.push_str("{}"),
            Value::Foreign(o) => return Err(DumpError::NotSerializable(o.type_name)),
        }
        Ok(())
    }

    fn int(&mut self, n: &PyInt) -> Result<(), DumpError> {
        if n.digits().len() > MAX_INT_DIGITS {
            return Err(DumpError::IntDigits);
        }
        self.out.push_str(&n.to_string());
        Ok(())
    }

    fn float(&mut self, f: f64) -> Result<(), DumpError> {
        let text = if f.is_nan() {
            "NaN".to_owned()
        } else if f.is_infinite() {
            if f > 0.0 { "Infinity" } else { "-Infinity" }.to_owned()
        } else {
            float::repr(f)
        };
        if !f.is_finite() && !self.opts.allow_nan {
            return Err(DumpError::NonFiniteFloat(f));
        }
        self.out.push_str(&text);
        Ok(())
    }

    /// `encode_basestring_ascii` or `encode_basestring`.
    fn string(&mut self, s: &PyStr) {
        let ascii = self.opts.ensure_ascii;
        self.out.push_str("\"");
        for cp in s.code_points() {
            match cp {
                0x22 => self.out.push_str("\\\""),
                0x5C => self.out.push_str("\\\\"),
                0x0A => self.out.push_str("\\n"),
                0x0D => self.out.push_str("\\r"),
                0x09 => self.out.push_str("\\t"),
                0x08 => self.out.push_str("\\b"),
                0x0C => self.out.push_str("\\f"),
                0x00..=0x1F => self.out.push_str(&format!("\\u{cp:04x}")),
                0x20..=0x7E => {
                    let pushed = self.out.push_code_point(cp);
                    debug_assert!(pushed, "a code point of a string is at most U+10FFFF");
                }
                _ if !ascii => {
                    let pushed = self.out.push_code_point(cp);
                    debug_assert!(pushed, "a code point of a string is at most U+10FFFF");
                }
                0x10000.. => {
                    let v = cp - 0x10000;
                    let (hi, lo) = (0xD800 + (v >> 10), 0xDC00 + (v & 0x3FF));
                    self.out.push_str(&format!("\\u{hi:04x}\\u{lo:04x}"));
                }
                _ => self.out.push_str(&format!("\\u{cp:04x}")),
            }
        }
        self.out.push_str("\"");
    }
}
