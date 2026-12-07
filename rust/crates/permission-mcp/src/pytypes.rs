//! Python values as the server meets them: truthiness, `str()` / `repr()` of JSON values, and the two bridges
//! between Python's `str` (which can hold lone surrogates) and Rust's `String` (which cannot).
//!
//! `pyjson::loads` takes a `&str`, but Python's `json.loads` also accepts text with lone surrogates (what
//! `surrogateescape` makes of invalid UTF-8 on stdin, what `surrogatepass` makes of an encoded surrogate in the
//! bridge's reply). Such a code point is carried through the parser as a private-use character of plane 16
//! (`U+10F000 + (cp - 0xD800)`) and turned back into the surrogate in the parsed value ([`unmap`]).

use pyjson::{Dict, PyStr, Value, float};
use pytext::chars;

const MAP_BASE: u32 = 0x10_F000;

/// Python truthiness of a JSON value.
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
        Value::Foreign(_) => true,
    }
}

/// `d.get(key)`.
#[must_use]
pub fn get<'a>(d: &'a Dict, key: &str) -> Option<&'a Value> {
    d.get(&PyStr::from(key))
}

/// A dict value from ordered pairs.
#[must_use]
pub fn dict_of(pairs: Vec<(&str, Value)>) -> Value {
    let mut d = Dict::new();
    for (k, v) in pairs {
        d.insert(PyStr::from(k), v);
    }
    Value::Dict(d)
}

/// Whether the value is the `str` `text`.
#[must_use]
pub fn is_str(v: Option<&Value>, text: &str) -> bool {
    matches!(v, Some(Value::Str(s)) if s.as_wtf8() == text.as_bytes())
}

/// `str(v)`: a str is itself, anything else is its `repr`.
#[must_use]
pub fn py_str(v: &Value) -> PyStr {
    if let Value::Str(s) = v {
        return s.clone();
    }
    let mut out = PyStr::new();
    repr_into(v, &mut out);
    out
}

/// `repr(v)` appended to `out`.
pub fn repr_into(v: &Value, out: &mut PyStr) {
    match v {
        Value::Null => out.push_str("None"),
        Value::Bool(true) => out.push_str("True"),
        Value::Bool(false) => out.push_str("False"),
        Value::Int(n) => out.push_str(&n.to_string()),
        Value::Float(f) => out.push_str(&float::repr(*f)),
        Value::Str(s) => str_repr(s, out),
        Value::List(items) => {
            out.push_str("[");
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                repr_into(item, out);
            }
            out.push_str("]");
        }
        Value::Dict(d) => {
            out.push_str("{");
            for (i, (k, item)) in d.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                str_repr(k, out);
                out.push_str(": ");
                repr_into(item, out);
            }
            out.push_str("}");
        }
        Value::Foreign(_) => out.push_str("<object>"),
    }
}

/// `repr(str)` (`unicode_repr`): quotes chosen like Python, escapes `\\ \n \r \t`, `\xNN`, `\uNNNN`, `\UNNNNNNNN`
/// for what `str.isprintable` refuses.
fn str_repr(s: &PyStr, out: &mut PyStr) {
    let cps: Vec<u32> = s.code_points().collect();
    let quote = if cps.contains(&0x27) && !cps.contains(&0x22) {
        '"'
    } else {
        '\''
    };
    out.push_str(&quote.to_string());
    for cp in cps {
        match cp {
            0x5C => out.push_str("\\\\"),
            0x0A => out.push_str("\\n"),
            0x0D => out.push_str("\\r"),
            0x09 => out.push_str("\\t"),
            c if c == u32::from(quote) => {
                out.push_str("\\");
                out.push_str(&quote.to_string());
            }
            c if c < 0x20 || c == 0x7F => out.push_str(&format!("\\x{c:02x}")),
            c if c < 0x7F || chars::isprintable(c) => {
                let _ = out.push_code_point(c);
            }
            c if c <= 0xFF => out.push_str(&format!("\\x{c:02x}")),
            c if c <= 0xFFFF => out.push_str(&format!("\\u{c:04x}")),
            c => out.push_str(&format!("\\U{c:08x}")),
        }
    }
    out.push_str(&quote.to_string());
}

/// `bytes.decode("utf-8", "surrogateescape")`: each byte that is not valid UTF-8 becomes U+DC80..U+DCFF.
#[must_use]
pub fn decode_escape(bytes: &[u8]) -> PyStr {
    let mut out = PyStr::new();
    let mut rest = bytes;
    loop {
        match std::str::from_utf8(rest) {
            Ok(text) => {
                out.push_str(text);
                return out;
            }
            Err(e) => {
                let (good, bad) = rest.split_at(e.valid_up_to());
                if let Ok(text) = std::str::from_utf8(good) {
                    out.push_str(text);
                }
                let n = e.error_len().unwrap_or(bad.len()).max(1).min(bad.len());
                for &b in &bad[..n] {
                    let _ = out.push_code_point(0xDC00 + u32::from(b));
                }
                rest = &bad[n..];
            }
        }
    }
}

/// The text for `pyjson::loads`: a lone surrogate becomes its private-use stand-in. The flag says whether any did.
#[must_use]
pub fn to_mapped(s: &PyStr) -> (String, bool) {
    if let Some(text) = s.as_str() {
        return (text.to_owned(), false);
    }
    let text = s
        .code_points()
        .map(|cp| {
            let cp = if (0xD800..=0xDFFF).contains(&cp) {
                MAP_BASE + (cp - 0xD800)
            } else {
                cp
            };
            char::from_u32(cp).unwrap_or('\u{FFFD}')
        })
        .collect();
    (text, true)
}

fn unmap_str(s: &PyStr) -> PyStr {
    let mut out = PyStr::new();
    for cp in s.code_points() {
        let cp = if (MAP_BASE..MAP_BASE + 0x800).contains(&cp) {
            cp - MAP_BASE + 0xD800
        } else {
            cp
        };
        let _ = out.push_code_point(cp);
    }
    out
}

/// Turns the stand-ins of [`to_mapped`] back into surrogates, in every string and key of a parsed value.
pub fn unmap(v: &mut Value) {
    match v {
        Value::Str(s) => *s = unmap_str(s),
        Value::List(items) => items.iter_mut().for_each(unmap),
        Value::Dict(d) => {
            let old = std::mem::take(d);
            for (k, mut item) in old {
                unmap(&mut item);
                d.insert(unmap_str(&k), item);
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn load(text: &str) -> Value {
        pyjson::loads(text).unwrap()
    }

    fn s(v: &Value) -> String {
        py_str(v).to_string_lossy().into_owned()
    }

    #[test]
    fn str_of_values_is_pythons() {
        assert_eq!(s(&load("null")), "None");
        assert_eq!(s(&load("true")), "True");
        assert_eq!(s(&load("5")), "5");
        assert_eq!(s(&load("1.5")), "1.5");
        assert_eq!(s(&load("1e400")), "inf");
        assert_eq!(
            s(&load("[\"a\", 1, null, {\"k\": [false]}]")),
            "['a', 1, None, {'k': [False]}]"
        );
        assert_eq!(s(&load("\"x\"")), "x");
        assert_eq!(s(&load("[]")), "[]");
        assert_eq!(s(&load("{}")), "{}");
    }

    #[test]
    fn str_repr_quotes_and_escapes() {
        assert_eq!(s(&load("[\"it's\"]")), "[\"it's\"]");
        assert_eq!(s(&load("[\"a\\\"b'c\"]")), "['a\"b\\'c']");
        assert_eq!(
            s(&load(
                "[\"\\n\\t\\\\ \\u0001 \\u007f \\u00e9 \\u200b \\ud83d\\ude00\"]"
            )),
            "['\\n\\t\\\\ \\x01 \\x7f \u{e9} \\u200b \u{1F600}']"
        );
        assert_eq!(s(&load("[\"\\udc80\"]")), "['\\udc80']");
        assert_eq!(s(&load("[\"\\u0085\"]")), "['\\x85']");
    }

    #[test]
    fn truthiness() {
        for (text, want) in [
            ("null", false),
            ("0", false),
            ("0.0", false),
            ("\"\"", false),
            ("[]", false),
            ("{}", false),
            ("false", false),
            ("1", true),
            ("\"0\"", true),
            ("[0]", true),
            ("{\"a\": 0}", true),
            ("true", true),
            ("NaN", true),
            ("-0.0", false),
        ] {
            assert_eq!(truthy(&load(text)), want, "{text}");
        }
    }

    #[test]
    fn surrogateescape_round_trip() {
        let p = decode_escape(b"a\xffb\xe4\xb8");
        assert_eq!(
            p.code_points().collect::<Vec<_>>(),
            vec![0x61, 0xDCFF, 0x62, 0xDCE4, 0xDCB8]
        );
        let (mapped, flag) = to_mapped(&p);
        assert!(flag);
        let mut v = pyjson::loads(&format!("{{\"{mapped}\": [\"{mapped}\"]}}")).unwrap();
        unmap(&mut v);
        let text = pyjson::dumps(&v, &pyjson::DumpOptions::default()).unwrap();
        assert_eq!(
            text,
            "{\"a\\udcffb\\udce4\\udcb8\": [\"a\\udcffb\\udce4\\udcb8\"]}"
        );
        assert_eq!(decode_escape("é".as_bytes()).as_str(), Some("é"));
    }
}
