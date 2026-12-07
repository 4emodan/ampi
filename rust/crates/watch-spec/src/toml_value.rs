//! TOML to [`pyjson::Value`], the way Python 3.12's `tomllib.loads` builds its objects.
//!
//! The `toml` crate (TOML 1.0 as `toml` 0.8) does the parsing. What differs from `tomllib`, and how it is handled:
//!
//! * An integer is an exact Python `int`; the crate stops at 64 bits (`tomllib` takes any size). A literal that does
//!   not fit is read out of the text at the place the crate names, replaced by a unique 64-bit stand-in that the text does
//!   not contain, and put back as the exact `int` when the document is converted.
//! * A table keeps its keys in document order (`preserve_order`), as a Python dict does.
//! * A date, time or datetime becomes a table with the single key `"\0datetime"` and the TOML text as its value.
//!   `tomllib` returns a `datetime` object, which the checks of `watch_spec.py` refuse wherever they look at the
//!   type (a number, text or list is expected) and which is kept untouched in free-form places (`args`,
//!   `input`). A table is refused in the same places and kept in the same places, and the key cannot come out
//!   of a document (TOML keys cannot hold U+0000), so the two can never be confused.
//! * Error messages are the crate's, not `tomllib`'s (see [`crate::Error::Toml`]).

use pyjson::{Dict, PyInt, PyStr, Value};

/// The key of the table that stands for a TOML date or time.
pub const DATETIME_KEY: &str = "\u{0}datetime";

fn convert(v: &toml::Value) -> Value {
    match v {
        toml::Value::String(s) => Value::str(s),
        toml::Value::Integer(n) => Value::Int(PyInt::from_i64(*n)),
        toml::Value::Float(f) => Value::Float(*f),
        toml::Value::Boolean(b) => Value::Bool(*b),
        toml::Value::Datetime(d) => {
            let mut table = Dict::new();
            table.insert(PyStr::from(DATETIME_KEY), Value::str(&d.to_string()));
            Value::Dict(table)
        }
        toml::Value::Array(items) => Value::List(items.iter().map(convert).collect()),
        toml::Value::Table(t) => table(t),
    }
}

fn table(t: &toml::Table) -> Value {
    let mut out = Dict::with_capacity(t.len());
    for (k, v) in t {
        out.insert(PyStr::from(k.as_str()), convert(v));
    }
    Value::Dict(out)
}

/// `tomllib.loads(text)`.
///
/// # Errors
/// The message of the parser, with ` (at line L, column C)` where it knows the place.
pub fn loads(text: &str) -> Result<Value, String> {
    // tomllib reads U+FEFF as the start of a statement and refuses it; the crate skips a byte order mark.
    if text.starts_with('\u{feff}') {
        return Err("Invalid statement (at line 1, column 1)".to_owned());
    }
    let mut src = text.to_owned();
    let mut big: Vec<(i64, PyInt)> = Vec::new();
    loop {
        let e = match src.parse::<toml::Table>() {
            Ok(t) => {
                let mut v = table(&t);
                if !big.is_empty() {
                    put_back(&mut v, &big);
                }
                return Ok(v);
            }
            Err(e) => e,
        };
        if e.message().starts_with("number too large")
            && big.len() < 500
            && let Some(span) = literal_span(&src, e.span())
            && let Some(literal) = src.get(span.clone())
            && let Some(int) = int_literal(literal)
        {
            let mut stand_in = i64::MIN + 1 + i64::try_from(big.len()).unwrap_or(0);
            while src.contains(&stand_in.to_string()) {
                stand_in += 1;
            }
            src.replace_range(span, &stand_in.to_string());
            big.push((stand_in, int));
            continue;
        }
        let at = e.span().map(|span| {
            let before = src.get(..span.start).unwrap_or("");
            let line = before.matches('\n').count() + 1;
            let col = before.rsplit('\n').next().map_or(0, |l| l.chars().count()) + 1;
            format!(" (at line {line}, column {col})")
        });
        return Err(format!("{}{}", e.message(), at.unwrap_or_default()));
    }
}

/// The crate names only the first character of an integer it cannot hold: the literal runs on over letters,
/// digits and underscores (a sign only at the start).
fn literal_span(src: &str, span: Option<std::ops::Range<usize>>) -> Option<std::ops::Range<usize>> {
    let start = span?.start;
    let rest = src.get(start..)?;
    let len = rest
        .char_indices()
        .take_while(|&(i, c)| {
            c.is_ascii_alphanumeric() || c == '_' || (i == 0 && (c == '+' || c == '-'))
        })
        .map(|(i, c)| i + c.len_utf8())
        .last()?;
    Some(start..start + len)
}

/// Swaps each stand-in integer for the exact value it stands for.
fn put_back(v: &mut Value, big: &[(i64, PyInt)]) {
    let mut stack: Vec<&mut Value> = vec![v];
    while let Some(v) = stack.pop() {
        match v {
            Value::Int(n) => {
                if let Some(found) = n.to_i64().and_then(|k| big.iter().find(|(s, _)| *s == k)) {
                    *n = found.1.clone();
                }
            }
            Value::List(items) => stack.extend(items.iter_mut()),
            Value::Dict(d) => stack.extend(d.values_mut()),
            _ => {}
        }
    }
}

/// The TOML integer literal `text` (decimal with single underscores between digits and no leading zero, or
/// `0x`/`0o`/`0b` digits) as an exact int; `None` for anything else, or for more than 4300 decimal digits.
fn int_literal(text: &str) -> Option<PyInt> {
    let (negative, body) = match text.as_bytes().first()? {
        b'-' => (true, &text[1..]),
        b'+' => (false, &text[1..]),
        _ => (false, text),
    };
    let radix_digits = |digits: &str, radix: u32| -> Option<String> {
        let mut dec: Vec<u8> = vec![0];
        let mut prev_underscore = true;
        for c in digits.chars() {
            if c == '_' {
                if prev_underscore {
                    return None;
                }
                prev_underscore = true;
                continue;
            }
            prev_underscore = false;
            let mut carry = c.to_digit(radix)?;
            for d in &mut dec {
                let n = u32::from(*d) * radix + carry;
                *d = u8::try_from(n % 10).ok()?;
                carry = n / 10;
            }
            while carry > 0 {
                dec.push(u8::try_from(carry % 10).ok()?);
                carry /= 10;
            }
            if dec.len() > 4300 {
                return None;
            }
        }
        if prev_underscore {
            return None;
        }
        Some(dec.iter().rev().map(|d| char::from(b'0' + d)).collect())
    };
    let digits = if let Some(rest) = body.strip_prefix("0x") {
        (!negative && !text.starts_with('+')).then(|| radix_digits(rest, 16))??
    } else if let Some(rest) = body.strip_prefix("0o") {
        (!negative && !text.starts_with('+')).then(|| radix_digits(rest, 8))??
    } else if let Some(rest) = body.strip_prefix("0b") {
        (!negative && !text.starts_with('+')).then(|| radix_digits(rest, 2))??
    } else {
        if body.starts_with('0') {
            return None;
        }
        radix_digits(body, 10)?
    };
    let digits = digits.trim_start_matches('0');
    let digits = if digits.is_empty() { "0" } else { digits };
    PyInt::from_decimal(&format!("{}{digits}", if negative { "-" } else { "" }))
}
