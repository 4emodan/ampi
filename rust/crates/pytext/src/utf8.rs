//! Python's UTF-8 decoder, as far as its `UnicodeDecodeError` goes: where a bad sequence starts and ends and which
//! of the three reasons CPython (3.12, `unicodeobject.c`) gives. `bytes.decode("utf-8")` (strict) and
//! `bytes.decode("utf-8", "surrogatepass")` differ only in that the second accepts the three-byte forms of the
//! surrogates (`ED A0..BF 80..BF`).

use std::fmt;

/// Why a sequence is bad.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reason {
    /// A byte that cannot begin a sequence.
    InvalidStart,
    /// A byte in the sequence that is not a valid continuation (or is out of range for the lead byte).
    InvalidContinuation,
    /// The input ends inside a sequence.
    UnexpectedEnd,
}

impl Reason {
    /// `UnicodeDecodeError.reason`.
    #[must_use]
    pub fn text(self) -> &'static str {
        match self {
            Self::InvalidStart => "invalid start byte",
            Self::InvalidContinuation => "invalid continuation byte",
            Self::UnexpectedEnd => "unexpected end of data",
        }
    }
}

/// A `UnicodeDecodeError` of `bytes.decode("utf-8")`: `start` and `end` are its attributes (`end` is exclusive).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DecodeError {
    /// `exc.start`.
    pub start: usize,
    /// `exc.end`.
    pub end: usize,
    /// `exc.reason`.
    pub reason: Reason,
    /// The offending byte at `start` (what `str(exc)` shows for a one-byte range).
    pub byte: u8,
}

impl fmt::Display for DecodeError {
    /// `str(exc)`.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.end == self.start + 1 {
            write!(
                f,
                "'utf-8' codec can't decode byte 0x{:02x} in position {}: {}",
                self.byte,
                self.start,
                self.reason.text()
            )
        } else {
            write!(
                f,
                "'utf-8' codec can't decode bytes in position {}-{}: {}",
                self.start,
                self.end - 1,
                self.reason.text()
            )
        }
    }
}

impl std::error::Error for DecodeError {}

/// Decodes the character at `b[i]` (which must exist): its code point and its length in bytes.
///
/// # Errors
/// The `UnicodeDecodeError` Python raises there.
pub fn decode_at(b: &[u8], i: usize, surrogatepass: bool) -> Result<(u32, usize), DecodeError> {
    let Some(&c) = b.get(i) else {
        return Err(DecodeError {
            start: i,
            end: i + 1,
            reason: Reason::UnexpectedEnd,
            byte: 0,
        });
    };
    let err = |end: usize, reason: Reason| DecodeError {
        start: i,
        end,
        reason,
        byte: c,
    };
    if c < 0x80 {
        return Ok((u32::from(c), 1));
    }
    // (bytes after the first, the allowed range of the second byte)
    let (need, lo, hi) = match c {
        0xC2..=0xDF => (1, 0x80, 0xBF),
        0xE0 => (2, 0xA0, 0xBF),
        0xED => (2, 0x80, 0x9F),
        0xE1..=0xEF => (2, 0x80, 0xBF),
        0xF0 => (3, 0x90, 0xBF),
        0xF1..=0xF3 => (3, 0x80, 0xBF),
        0xF4 => (3, 0x80, 0x8F),
        _ => return Err(err(i + 1, Reason::InvalidStart)),
    };
    // surrogatepass: ED A0..BF 80..BF is a surrogate; anything else after ED A0..BF is the strict error
    let (lo, hi) = if surrogatepass
        && c == 0xED
        && matches!(b.get(i + 1), Some(0xA0..=0xBF))
        && matches!(b.get(i + 2), Some(0x80..=0xBF))
    {
        (0x80, 0xBF)
    } else {
        (lo, hi)
    };
    let mut cp = match need {
        1 => u32::from(c & 0x1F),
        2 => u32::from(c & 0x0F),
        _ => u32::from(c & 0x07),
    };
    for k in 1..=need {
        let Some(&n) = b.get(i + k) else {
            return Err(err(i + k, Reason::UnexpectedEnd));
        };
        let ok = if k == 1 {
            (lo..=hi).contains(&n)
        } else {
            n & 0xC0 == 0x80
        };
        if !ok {
            return Err(err(i + k, Reason::InvalidContinuation));
        }
        cp = (cp << 6) | u32::from(n & 0x3F);
    }
    Ok((cp, need + 1))
}

/// Checks that `b` decodes (`bytes.decode("utf-8")`, or with `surrogatepass`).
///
/// # Errors
/// The first `UnicodeDecodeError`.
pub fn validate(b: &[u8], surrogatepass: bool) -> Result<(), DecodeError> {
    let mut i = 0;
    while i < b.len() {
        i += decode_at(b, i, surrogatepass)?.1;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used, clippy::indexing_slicing)]
    use super::*;

    fn short(r: Result<(), DecodeError>) -> String {
        match r {
            Ok(()) => "ok".to_owned(),
            Err(e) => format!(
                "{},{},{}",
                e.start,
                e.end,
                match e.reason {
                    Reason::InvalidStart => 'S',
                    Reason::InvalidContinuation => 'C',
                    Reason::UnexpectedEnd => 'E',
                }
            ),
        }
    }

    /// Every case of `tests/data/utf8_decode.txt` was decoded by Python 3.12.3 (strict and surrogatepass).
    #[test]
    fn same_as_python() {
        let table = include_str!("../tests/data/utf8_decode.txt");
        let mut n = 0;
        for line in table.lines() {
            let f: Vec<&str> = line.split(' ').collect();
            let bytes: Vec<u8> = (0..f[0].len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&f[0][i..i + 2], 16).unwrap())
                .collect();
            assert_eq!(short(validate(&bytes, false)), f[1], "strict {}", f[0]);
            assert_eq!(
                short(validate(&bytes, true)),
                f[2],
                "surrogatepass {}",
                f[0]
            );
            n += 1;
        }
        assert!(n > 9000);
    }

    #[test]
    fn texts() {
        let t = |b: &[u8]| validate(b, false).unwrap_err().to_string();
        assert_eq!(
            t(b"\xff\n"),
            "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"
        );
        assert_eq!(
            t(b"ab\xe4\xb8"),
            "'utf-8' codec can't decode bytes in position 2-3: unexpected end of data"
        );
        assert_eq!(
            t(b"\xe4\xb8\x41"),
            "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte"
        );
        assert_eq!(
            t(b"\xe4\x41"),
            "'utf-8' codec can't decode byte 0xe4 in position 0: invalid continuation byte"
        );
    }

    #[test]
    fn after_ed_only_80_to_9f() {
        for b in [&b"0123456789abc\xed\xa0\x41"[..], b"0123456789abc\xed\xa0"] {
            for sp in [false, true] {
                assert_eq!(
                    validate(b, sp).unwrap_err().to_string(),
                    "'utf-8' codec can't decode byte 0xed in position 13: invalid continuation byte"
                );
            }
        }
        assert!(validate(b"\xed\xa0\x80", true).is_ok());
        assert!(validate(b"\xed\xa0\x80", false).is_err());
    }
}
