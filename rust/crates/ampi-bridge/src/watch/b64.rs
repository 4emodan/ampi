//! Base64 as the engine uses it (`base64.b64encode`, `base64.b64decode(d)` and `b64decode(d, validate=True)`), written
//! here because the `base64` crate is only a dev-dependency of this crate (no new dependencies in 2e).

const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// `base64.b64encode(data).decode()`.
#[must_use]
pub fn encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            chunk.get(1).copied().unwrap_or(0),
            chunk.get(2).copied().unwrap_or(0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        let pick = |shift: u32| char::from(ALPHABET[((n >> shift) & 63) as usize]);
        out.push(pick(18));
        out.push(pick(12));
        out.push(if chunk.len() > 1 { pick(6) } else { '=' });
        out.push(if chunk.len() > 2 { pick(0) } else { '=' });
    }
    out
}

fn value(c: u8) -> Option<u8> {
    match c {
        b'A'..=b'Z' => Some(c - b'A'),
        b'a'..=b'z' => Some(c - b'a' + 26),
        b'0'..=b'9' => Some(c - b'0' + 52),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

/// `base64.b64decode(v)` of a JSON value: a str is decoded, anything else is Python's `TypeError`.
///
/// # Errors
/// Python's exception.
pub fn decode_value(v: &pyjson::Value) -> Result<Vec<u8>, super::PyError> {
    match v {
        pyjson::Value::Str(s) => {
            decode(&s.to_string_lossy()).map_err(|e| super::PyError::new(e.class, e.text))
        }
        other => Err(super::PyError::type_error(format!(
            "argument should be a bytes-like object or ASCII string, not '{}'",
            other.type_name()
        ))),
    }
}

/// What Python raises: its class (`Error` is `binascii.Error`, `ValueError` for non-ASCII text) and its text.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DecodeError {
    /// The exception's class name.
    pub class: &'static str,
    /// `str(e)`.
    pub text: String,
}

impl std::fmt::Display for DecodeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.text)
    }
}

fn error(text: impl Into<String>) -> DecodeError {
    DecodeError {
        class: "Error",
        text: text.into(),
    }
}

/// `base64.b64decode(text)` (no `validate`): characters outside the alphabet are skipped, `=` ends the data once its
/// quad is complete (CPython 3.12's `binascii.a2b_base64`).
///
/// # Errors
/// Python's exception (`binascii.Error`, or `ValueError` for text that is not ASCII).
pub fn decode(text: &str) -> Result<Vec<u8>, DecodeError> {
    decode_with(text, false)
}

/// `base64.b64decode(text, validate=True)` (`strict_mode`): leading padding, a character outside the alphabet, data
/// after padding started, and data after the padding is complete are errors.
///
/// # Errors
/// As [`decode`].
pub fn decode_strict(text: &str) -> Result<Vec<u8>, DecodeError> {
    decode_with(text, true)
}

fn decode_with(text: &str, strict: bool) -> Result<Vec<u8>, DecodeError> {
    if !text.is_ascii() {
        // `str.encode("ascii")` in `_bytes_from_decode_data`
        return Err(DecodeError {
            class: "ValueError",
            text: "string argument should contain only ASCII characters".to_owned(),
        });
    }
    let bytes = text.as_bytes();
    if strict && bytes.first() == Some(&b'=') {
        return Err(error("Leading padding not allowed"));
    }
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len() / 4 * 3);
    let mut left: u8 = 0;
    let mut quad = 0usize;
    let mut pads = 0usize;
    let mut padding_started = false;
    for (i, &c) in bytes.iter().enumerate() {
        if c == b'=' {
            padding_started = true;
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    if strict && i + 1 < bytes.len() {
                        return Err(error("Excess data after padding"));
                    }
                    return Ok(out);
                }
            }
            continue;
        }
        let Some(v) = value(c) else {
            if strict {
                return Err(error("Only base64 data is allowed"));
            }
            continue;
        };
        if strict && padding_started {
            return Err(error("Discontinuous padding not allowed"));
        }
        pads = 0;
        match quad {
            0 => {
                quad = 1;
                left = v;
            }
            1 => {
                quad = 2;
                out.push((left << 2) | (v >> 4));
                left = v & 0x0f;
            }
            2 => {
                quad = 3;
                out.push((left << 4) | (v >> 2));
                left = v & 0x03;
            }
            _ => {
                quad = 0;
                out.push((left << 6) | v);
                left = 0;
            }
        }
    }
    match quad {
        0 => Ok(out),
        1 => Err(error(format!(
            "Invalid base64-encoded string: number of data characters ({}) cannot be 1 more than a multiple of 4",
            out.len() / 3 * 4 + 1
        ))),
        _ => Err(error("Incorrect padding")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_round_trips_every_length() {
        for n in 0..40u8 {
            let data: Vec<u8> = (0..n).map(|i| i.wrapping_mul(37)).collect();
            assert_eq!(decode(&encode(&data)).unwrap(), data);
            assert_eq!(decode_strict(&encode(&data)).unwrap(), data);
        }
        assert_eq!(encode(b"hello"), "aGVsbG8=");
    }

    #[test]
    fn a_lenient_decode_drops_what_is_not_the_alphabet() {
        assert_eq!(
            decode(
                "aGVs
bG8="
            )
            .unwrap(),
            b"hello"
        );
        assert_eq!(decode("aGVsbG8").unwrap_err().text, "Incorrect padding");
        assert!(decode_strict("aGVs bG8=").is_err());
        assert!(decode_strict("aGVsbG8===").is_err());
        assert_eq!(decode("\u{e9}").unwrap_err().class, "ValueError");
    }

    /// Every case of `tests/vectors/watch_b64.json`, recorded from Python 3.12.3 by `gen_b64_vectors.py`.
    #[test]
    fn it_matches_python_3_12_3_on_every_recorded_case() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/vectors/watch_b64.json");
        let doc = pyjson::loads(&std::fs::read_to_string(path).unwrap()).unwrap();
        let pyjson::Value::Dict(ref doc) = doc else {
            panic!("not a dict")
        };
        let Some(pyjson::Value::List(cases)) = doc.get(&pyjson::PyStr::from("cases")) else {
            panic!("no cases")
        };
        let text = |v: &pyjson::Value| match v {
            pyjson::Value::Str(s) => s.to_string_lossy().into_owned(),
            other => panic!("{other:?}"),
        };
        let mut n = 0;
        for case in cases {
            let pyjson::Value::List(c) = case else {
                panic!()
            };
            let input = text(&c[0]);
            for (mode, expected) in [(false, &c[1]), (true, &c[2])] {
                let pyjson::Value::List(e) = expected else {
                    panic!()
                };
                let got = if mode {
                    decode_strict(&input)
                } else {
                    decode(&input)
                };
                let label = format!("{input:?} strict={mode}");
                match (text(&e[0]).as_str(), got) {
                    ("ok", Ok(raw)) => {
                        let hex: String = raw.iter().map(|b| format!("{b:02x}")).collect();
                        assert_eq!(hex, text(&e[1]), "{label}");
                    }
                    ("err", Err(err)) => {
                        assert_eq!(err.class, text(&e[1]), "{label}");
                        assert_eq!(err.text, text(&e[2]), "{label}");
                    }
                    (want, got) => panic!("{label}: Python {want}, Rust {got:?}"),
                }
                n += 1;
            }
        }
        assert!(n > 20_000, "{n}");
    }
}
