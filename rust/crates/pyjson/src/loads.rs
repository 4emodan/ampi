//! `json.loads` for a `str`: a port of the C scanner of CPython 3.12.3 (`Modules/_json.c`), with its error
//! messages and positions, written without recursion (a hostile text cannot overflow the stack).

use crate::error::{LoadError, LoadErrorKind};
use crate::pystr::PyStr;
use crate::value::{Dict, MAX_INT_DIGITS, PyInt, Value};

/// How deep `json.loads` may nest before Python raises `RecursionError`: measured on this project's Python
/// 3.12.3 from a shallow call stack, 9,997 nested arrays or objects load and 9,998 fail. Python's limit depends on
/// the caller's own depth, so this is the shallow-stack value.
pub const MAX_DEPTH: usize = 9997;

/// `json.loads(text)`: NaN, Infinity and -Infinity are accepted, `1e400` is `inf`, integers are exact (up to
/// Python's 4300-digit limit), the last of duplicate keys wins at the first one's position, and a lone
/// surrogate escape stays in the string.
///
/// # Errors
/// [`LoadError`] with Python's message and position (see [`LoadErrorKind`]).
pub fn loads(text: &str) -> Result<Value, LoadError> {
    let mut p = Parser {
        text,
        b: text.as_bytes(),
        i: 0,
    };
    if text.starts_with('\u{feff}') {
        return Err(p.decode_error("Unexpected UTF-8 BOM (decode using utf-8-sig)", 0));
    }
    p.skip_ws();
    let value = p.parse_value()?;
    p.skip_ws();
    if p.i != p.b.len() {
        return Err(p.decode_error("Extra data", p.i));
    }
    Ok(value)
}

enum Frame {
    List(Vec<Value>),
    Object { map: Dict, key: PyStr },
}

struct Parser<'a> {
    text: &'a str,
    b: &'a [u8],
    /// Byte index.
    i: usize,
}

fn is_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

impl Parser<'_> {
    fn decode_error(&self, msg: &str, byte_pos: usize) -> LoadError {
        let before = self.text.get(..byte_pos).unwrap_or(self.text);
        let pos = before.chars().count();
        let lineno = before.bytes().filter(|&b| b == b'\n').count() + 1;
        let colno = match before.rfind('\n') {
            Some(nl) => before[nl + 1..].chars().count() + 1,
            None => pos + 1,
        };
        LoadError {
            kind: LoadErrorKind::Decode,
            msg: msg.to_owned(),
            pos,
            lineno,
            colno,
        }
    }

    fn skip_ws(&mut self) {
        while self.b.get(self.i).copied().is_some_and(is_ws) {
            self.i += 1;
        }
    }

    fn peek(&self) -> Option<u8> {
        self.b.get(self.i).copied()
    }

    fn starts_with(&self, lit: &str) -> bool {
        self.b
            .get(self.i..)
            .is_some_and(|rest| rest.starts_with(lit.as_bytes()))
    }

    /// `what` is `object` or `array`: CPython's `Py_EnterRecursiveCall(" while decoding a JSON <what> from a
    /// unicode string")`.
    fn recursion(&self, what: &str) -> LoadError {
        LoadError {
            kind: LoadErrorKind::Recursion,
            msg: format!(
                "maximum recursion depth exceeded while decoding a JSON {what} from a unicode string"
            ),
            pos: 0,
            lineno: 1,
            colno: 1,
        }
    }

    /// Reads one object key and the `:` after it; `self.i` is just after the `,` or `{` and the whitespace.
    fn parse_key(&mut self) -> Result<PyStr, LoadError> {
        if self.peek() != Some(b'"') {
            return Err(
                self.decode_error("Expecting property name enclosed in double quotes", self.i)
            );
        }
        let key = self.parse_string()?;
        self.skip_ws();
        if self.peek() != Some(b':') {
            return Err(self.decode_error("Expecting ':' delimiter", self.i));
        }
        self.i += 1;
        self.skip_ws();
        Ok(key)
    }

    fn parse_value(&mut self) -> Result<Value, LoadError> {
        let mut stack: Vec<Frame> = Vec::new();
        'value: loop {
            // read one value starting at self.i
            let mut value = match self.peek() {
                None => return Err(self.decode_error("Expecting value", self.i)),
                Some(b'"') => Value::Str(self.parse_string()?),
                Some(b'{') => {
                    if stack.len() >= MAX_DEPTH {
                        return Err(self.recursion("object"));
                    }
                    self.i += 1;
                    self.skip_ws();
                    if self.peek() == Some(b'}') {
                        self.i += 1;
                        Value::Dict(Dict::new())
                    } else {
                        let key = self.parse_key()?;
                        stack.push(Frame::Object {
                            map: Dict::new(),
                            key,
                        });
                        continue 'value;
                    }
                }
                Some(b'[') => {
                    if stack.len() >= MAX_DEPTH {
                        return Err(self.recursion("array"));
                    }
                    self.i += 1;
                    self.skip_ws();
                    if self.peek() == Some(b']') {
                        self.i += 1;
                        Value::List(Vec::new())
                    } else {
                        stack.push(Frame::List(Vec::new()));
                        continue 'value;
                    }
                }
                Some(b'n') if self.starts_with("null") => {
                    self.i += 4;
                    Value::Null
                }
                Some(b't') if self.starts_with("true") => {
                    self.i += 4;
                    Value::Bool(true)
                }
                Some(b'f') if self.starts_with("false") => {
                    self.i += 5;
                    Value::Bool(false)
                }
                Some(b'N') if self.starts_with("NaN") => {
                    self.i += 3;
                    Value::Float(f64::NAN)
                }
                Some(b'I') if self.starts_with("Infinity") => {
                    self.i += 8;
                    Value::Float(f64::INFINITY)
                }
                Some(b'-') if self.starts_with("-Infinity") => {
                    self.i += 9;
                    Value::Float(f64::NEG_INFINITY)
                }
                Some(_) => self.parse_number()?,
            };
            // attach the finished value to its container, closing containers while they end
            loop {
                match stack.last_mut() {
                    None => return Ok(value),
                    Some(Frame::List(items)) => {
                        items.push(value);
                        self.skip_ws();
                        match self.peek() {
                            Some(b']') => {
                                self.i += 1;
                                value = match stack.pop() {
                                    Some(Frame::List(items)) => Value::List(items),
                                    _ => Value::Null,
                                };
                            }
                            Some(b',') => {
                                self.i += 1;
                                self.skip_ws();
                                continue 'value;
                            }
                            _ => return Err(self.decode_error("Expecting ',' delimiter", self.i)),
                        }
                    }
                    Some(Frame::Object { map, key }) => {
                        map.insert(std::mem::take(key), value);
                        self.skip_ws();
                        match self.peek() {
                            Some(b'}') => {
                                self.i += 1;
                                value = match stack.pop() {
                                    Some(Frame::Object { map, .. }) => Value::Dict(map),
                                    _ => Value::Null,
                                };
                            }
                            Some(b',') => {
                                self.i += 1;
                                self.skip_ws();
                                let next = self.parse_key()?;
                                if let Some(Frame::Object { key, .. }) = stack.last_mut() {
                                    *key = next;
                                }
                                continue 'value;
                            }
                            _ => return Err(self.decode_error("Expecting ',' delimiter", self.i)),
                        }
                    }
                }
            }
        }
    }

    /// `_match_number_unicode`.
    fn parse_number(&mut self) -> Result<Value, LoadError> {
        let start = self.i;
        let b = self.b;
        let at = |i: usize| b.get(i).copied();
        let digit = |i: usize| at(i).is_some_and(|c| c.is_ascii_digit());
        let mut i = start;
        if at(i) == Some(b'-') {
            i += 1;
        }
        match at(i) {
            Some(b'1'..=b'9') => {
                i += 1;
                while digit(i) {
                    i += 1;
                }
            }
            Some(b'0') => i += 1,
            _ => return Err(self.decode_error("Expecting value", start)),
        }
        let mut is_float = false;
        if at(i) == Some(b'.') && digit(i + 1) {
            is_float = true;
            i += 2;
            while digit(i) {
                i += 1;
            }
        }
        if matches!(at(i), Some(b'e' | b'E')) {
            let mut j = i + 1;
            if matches!(at(j), Some(b'-' | b'+')) {
                j += 1;
            }
            if digit(j) {
                while digit(j) {
                    j += 1;
                }
                is_float = true;
                i = j;
            }
        }
        self.i = i;
        let numtext = self.text.get(start..i).unwrap_or("");
        if is_float {
            // Rust's parse is correctly rounded like Python's float(); overflow gives inf, underflow 0
            return Ok(Value::Float(numtext.parse::<f64>().unwrap_or(f64::NAN)));
        }
        let digits = numtext.trim_start_matches('-').len();
        if digits > MAX_INT_DIGITS {
            return Err(LoadError {
                kind: LoadErrorKind::IntDigits,
                msg: format!(
                    "Exceeds the limit ({MAX_INT_DIGITS} digits) for integer string conversion: value has {digits} digits; use sys.set_int_max_str_digits() to increase the limit"
                ),
                pos: 0,
                lineno: 1,
                colno: 1,
            });
        }
        match PyInt::from_decimal(numtext) {
            Some(n) => Ok(Value::Int(n)),
            None => Err(self.decode_error("Expecting value", start)),
        }
    }

    /// `scanstring_unicode`; `self.i` is at the opening quote.
    fn parse_string(&mut self) -> Result<PyStr, LoadError> {
        let begin = self.i;
        let mut out = PyStr::new();
        let mut i = begin + 1;
        let b = self.b;
        loop {
            // plain run
            let run_start = i;
            while let Some(&c) = b.get(i) {
                if c == b'"' || c == b'\\' {
                    break;
                }
                if c < 0x20 {
                    return Err(self.decode_error("Invalid control character at", i));
                }
                i += 1;
            }
            if i > run_start
                && let Some(s) = self.text.get(run_start..i)
            {
                out.push_str(s);
            }
            match b.get(i) {
                None => return Err(self.decode_error("Unterminated string starting at", begin)),
                Some(b'"') => {
                    self.i = i + 1;
                    return Ok(out);
                }
                _ => {}
            }
            // a backslash at i
            i += 1;
            let Some(&esc) = b.get(i) else {
                return Err(self.decode_error("Unterminated string starting at", begin));
            };
            if esc != b'u' {
                let c = match esc {
                    b'"' => '"',
                    b'\\' => '\\',
                    b'/' => '/',
                    b'b' => '\u{8}',
                    b'f' => '\u{c}',
                    b'n' => '\n',
                    b'r' => '\r',
                    b't' => '\t',
                    _ => return Err(self.decode_error("Invalid \\escape", i - 1)),
                };
                let pushed = out.push_code_point(u32::from(c));
                debug_assert!(pushed, "a decoded or copied code point is at most U+10FFFF");
                i += 1;
                continue;
            }
            // \uXXXX at i-1 .. i+4
            let u_at = i;
            let first = hex4(b, i + 1);
            let after = i + 5;
            let Some(mut cp) = first.filter(|_| after < b.len()) else {
                return Err(self.decode_error("Invalid \\uXXXX escape", u_at));
            };
            i = after;
            if (0xD800..0xDC00).contains(&cp)
                && after + 6 < b.len()
                && b.get(after) == Some(&b'\\')
                && b.get(after + 1) == Some(&b'u')
            {
                let Some(cp2) = hex4(b, after + 2) else {
                    return Err(self.decode_error("Invalid \\uXXXX escape", after + 1));
                };
                if (0xDC00..0xE000).contains(&cp2) {
                    cp = 0x10000 + ((cp - 0xD800) << 10) + (cp2 - 0xDC00);
                    i = after + 6;
                }
            }
            let pushed = out.push_code_point(cp);
            debug_assert!(pushed, "a decoded or copied code point is at most U+10FFFF");
        }
    }
}

/// Four hex digits at `at`, or `None`.
fn hex4(b: &[u8], at: usize) -> Option<u32> {
    let mut v = 0u32;
    for k in 0..4 {
        let d = char::from(*b.get(at + k)?).to_digit(16)?;
        v = (v << 4) | d;
    }
    Some(v)
}
