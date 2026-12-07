//! `json.loads(bytes)`'s decoding step: `detect_encoding`, then `bytes.decode(enc, "surrogatepass")`, with
//! Python's `UnicodeDecodeError` texts for UTF-8.

use pyjson::PyStr;

/// What `json.detect_encoding` picks (`utf-8` for everything it does not recognise).
#[must_use]
pub fn detect_encoding(b: &[u8]) -> &'static str {
    if b.starts_with(&[0xFF, 0xFE, 0, 0]) || b.starts_with(&[0, 0, 0xFE, 0xFF]) {
        return "utf-32";
    }
    if b.starts_with(&[0xFF, 0xFE]) || b.starts_with(&[0xFE, 0xFF]) {
        return "utf-16";
    }
    if b.starts_with(&[0xEF, 0xBB, 0xBF]) {
        return "utf-8-sig";
    }
    if b.len() >= 4 {
        if b[0] == 0 {
            return if b[1] != 0 { "utf-16-be" } else { "utf-32-be" };
        }
        if b[1] == 0 {
            return if b[2] != 0 || b[3] != 0 {
                "utf-16-le"
            } else {
                "utf-32-le"
            };
        }
    } else if b.len() == 2 {
        if b[0] == 0 {
            return "utf-16-be";
        }
        if b[1] == 0 {
            return "utf-16-le";
        }
    }
    "utf-8"
}

/// `data.decode(detect_encoding(data), "surrogatepass")`. Only UTF-8 (with or without BOM) is decoded; for the
/// UTF-16 and UTF-32 forms the error says so (Python would decode them; no bridge sends them).
///
/// # Errors
/// The text of Python's `UnicodeDecodeError`.
pub fn decode_json_bytes(data: &[u8]) -> Result<PyStr, String> {
    match detect_encoding(data) {
        "utf-8" => decode_utf8_surrogatepass(data),
        "utf-8-sig" => decode_utf8_surrogatepass(data.get(3..).unwrap_or_default()),
        other => Err(format!(
            "'{other}' codec decoding is not supported by this port"
        )),
    }
}

fn unicode_error(bytes: &[u8], start: usize, end: usize, reason: &str) -> String {
    if end == start + 1 {
        let byte = bytes.get(start).copied().unwrap_or(0);
        format!("'utf-8' codec can't decode byte 0x{byte:02x} in position {start}: {reason}")
    } else {
        format!(
            "'utf-8' codec can't decode bytes in position {start}-{}: {reason}",
            end - 1
        )
    }
}

/// `bytes.decode("utf-8", "surrogatepass")`.
///
/// # Errors
/// The text of Python's `UnicodeDecodeError`.
pub fn decode_utf8_surrogatepass(b: &[u8]) -> Result<PyStr, String> {
    let mut out = PyStr::new();
    let mut i = 0;
    while i < b.len() {
        let c = b[i];
        if c < 0x80 {
            let _ = out.push_code_point(u32::from(c));
            i += 1;
            continue;
        }
        // (bytes after the first, the allowed range of the second byte)
        let (need, lo, hi) = match c {
            0xC2..=0xDF => (1, 0x80, 0xBF),
            0xE0 => (2, 0xA0, 0xBF),
            0xE1..=0xEF => (2, 0x80, 0xBF),
            0xF0 => (3, 0x90, 0xBF),
            0xF1..=0xF3 => (3, 0x80, 0xBF),
            0xF4 => (3, 0x80, 0x8F),
            _ => return Err(unicode_error(b, i, i + 1, "invalid start byte")),
        };
        let mut cp = match need {
            1 => u32::from(c & 0x1F),
            2 => u32::from(c & 0x0F),
            _ => u32::from(c & 0x07),
        };
        for k in 1..=need {
            let Some(&n) = b.get(i + k) else {
                return Err(unicode_error(b, i, i + k, "unexpected end of data"));
            };
            let ok = if k == 1 {
                (lo..=hi).contains(&n)
            } else {
                n & 0xC0 == 0x80
            };
            if !ok {
                return Err(unicode_error(b, i, i + k, "invalid continuation byte"));
            }
            cp = (cp << 6) | u32::from(n & 0x3F);
        }
        let _ = out.push_code_point(cp);
        i += need + 1;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn err(b: &[u8]) -> String {
        decode_utf8_surrogatepass(b).unwrap_err()
    }

    #[test]
    fn python_error_texts() {
        assert_eq!(
            err(b"\xff\n"),
            "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"
        );
        assert_eq!(
            err(b"ab\x80"),
            "'utf-8' codec can't decode byte 0x80 in position 2: invalid start byte"
        );
        assert_eq!(
            err(b"\xe4\xb8"),
            "'utf-8' codec can't decode bytes in position 0-1: unexpected end of data"
        );
        assert_eq!(
            err(b"\xe4"),
            "'utf-8' codec can't decode byte 0xe4 in position 0: unexpected end of data"
        );
        assert_eq!(
            err(b"\xe4\x41"),
            "'utf-8' codec can't decode byte 0xe4 in position 0: invalid continuation byte"
        );
        assert_eq!(
            err(b"\xe4\xb8\x41"),
            "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte"
        );
        assert_eq!(
            err(b"\xc0\x80"),
            "'utf-8' codec can't decode byte 0xc0 in position 0: invalid start byte"
        );
        assert_eq!(
            err(b"\xf4\x90\x80\x80"),
            "'utf-8' codec can't decode byte 0xf4 in position 0: invalid continuation byte"
        );
    }

    #[test]
    fn valid_text_and_surrogates() {
        let p = decode_utf8_surrogatepass("é\u{1F600}".as_bytes()).unwrap();
        assert_eq!(p.as_str(), Some("é\u{1F600}"));
        let s = decode_utf8_surrogatepass(b"\xed\xa0\x80").unwrap();
        assert_eq!(s.code_points().collect::<Vec<_>>(), vec![0xD800]);
        assert_eq!(
            decode_json_bytes(b"\xef\xbb\xbf{}").unwrap().as_str(),
            Some("{}")
        );
    }

    #[test]
    fn detection() {
        assert_eq!(detect_encoding(b"{}"), "utf-8");
        assert_eq!(detect_encoding(b"\0{\0}"), "utf-16-be");
        assert_eq!(detect_encoding(b"{\0}\0"), "utf-16-le");
        assert_eq!(detect_encoding(b"\xff\xfe{\0"), "utf-16");
    }
}
