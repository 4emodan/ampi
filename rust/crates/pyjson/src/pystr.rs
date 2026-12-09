//! `PyStr`: text that holds whatever a Python `str` can hold, including lone surrogates.
//!
//! `json.loads('"\\ud800"')` returns a str with a lone surrogate, and `json.dumps` of it writes `"\ud800"`; Rust's
//! `String` cannot hold one. A `PyStr` is WTF-8: UTF-8, except that a surrogate code point (U+D800..U+DFFF) is
//! stored as its own three bytes. Two adjacent surrogates are two code points (as in Python), never joined to
//! one astral character. For every string without a surrogate the bytes are exactly the UTF-8 text, so
//! [`PyStr::as_str`] is a free borrow. WTF-8 byte order is code point order, which is Python's `str` order
//! (what `sort_keys` needs), so the derived `Ord` is the right one.

use std::borrow::Cow;
use std::fmt;

/// A Python `str`.
#[derive(Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Default)]
pub struct PyStr(Vec<u8>);

impl PyStr {
    /// The empty string.
    #[must_use]
    pub fn new() -> Self {
        Self(Vec::new())
    }

    /// The text, if it has no lone surrogate (the usual case).
    #[must_use]
    pub fn as_str(&self) -> Option<&str> {
        std::str::from_utf8(&self.0).ok()
    }

    /// The text with U+FFFD for each surrogate (for messages; never for data).
    #[must_use]
    pub fn to_string_lossy(&self) -> Cow<'_, str> {
        match self.as_str() {
            Some(s) => Cow::Borrowed(s),
            None => Cow::Owned(
                self.code_points()
                    .map(|cp| char::from_u32(cp).unwrap_or('\u{FFFD}'))
                    .collect(),
            ),
        }
    }

    /// The text as a `String`, or `None` if it holds a surrogate.
    #[must_use]
    pub fn into_string(self) -> Option<String> {
        String::from_utf8(self.0).ok()
    }

    /// Whether the string holds a surrogate code point (Python could not encode it as UTF-8).
    #[must_use]
    pub fn has_surrogate(&self) -> bool {
        self.as_str().is_none()
    }

    /// Appends text.
    pub fn push_str(&mut self, s: &str) {
        self.0.extend_from_slice(s.as_bytes());
    }

    /// Appends one code point; a surrogate is allowed. Returns `false` (and appends nothing) for a value above
    /// U+10FFFF.
    #[must_use = "false means the value was above U+10FFFF and nothing was appended"]
    pub fn push_code_point(&mut self, cp: u32) -> bool {
        if let Some(c) = char::from_u32(cp) {
            let mut buf = [0u8; 4];
            self.0.extend_from_slice(c.encode_utf8(&mut buf).as_bytes());
            true
        } else if (0xD800..=0xDFFF).contains(&cp) {
            self.0.push(0xE0 | (cp >> 12) as u8);
            self.0.push(0x80 | ((cp >> 6) & 0x3F) as u8);
            self.0.push(0x80 | (cp & 0x3F) as u8);
            true
        } else {
            false
        }
    }

    /// Appends another `PyStr`.
    pub fn push_py(&mut self, other: &PyStr) {
        self.0.extend_from_slice(&other.0);
    }

    /// The number of code points (`len(s)` in Python).
    #[must_use]
    pub fn len(&self) -> usize {
        self.code_points().count()
    }

    /// Whether the string is empty.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// The code points, surrogates included.
    pub fn code_points(&self) -> CodePoints<'_> {
        CodePoints {
            bytes: &self.0,
            i: 0,
        }
    }

    /// The WTF-8 bytes.
    #[must_use]
    pub fn as_wtf8(&self) -> &[u8] {
        &self.0
    }
}

/// Iterator over the code points of a [`PyStr`].
#[derive(Debug, Clone)]
pub struct CodePoints<'a> {
    bytes: &'a [u8],
    i: usize,
}

impl Iterator for CodePoints<'_> {
    type Item = u32;

    fn next(&mut self) -> Option<u32> {
        let b0 = *self.bytes.get(self.i)?;
        let cont = |k: usize| u32::from(self.bytes.get(self.i + k).copied().unwrap_or(0x80) & 0x3F);
        let (cp, len) = if b0 < 0x80 {
            (u32::from(b0), 1)
        } else if b0 < 0xE0 {
            ((u32::from(b0 & 0x1F) << 6) | cont(1), 2)
        } else if b0 < 0xF0 {
            ((u32::from(b0 & 0x0F) << 12) | (cont(1) << 6) | cont(2), 3)
        } else {
            (
                (u32::from(b0 & 0x07) << 18) | (cont(1) << 12) | (cont(2) << 6) | cont(3),
                4,
            )
        };
        self.i += len;
        Some(cp)
    }
}

impl From<&str> for PyStr {
    fn from(s: &str) -> Self {
        Self(s.as_bytes().to_vec())
    }
}

impl From<String> for PyStr {
    fn from(s: String) -> Self {
        Self(s.into_bytes())
    }
}

impl fmt::Debug for PyStr {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "PyStr(")?;
        for cp in self.code_points() {
            match char::from_u32(cp) {
                Some(c) => write!(f, "{}", c.escape_debug())?,
                None => write!(f, "\\u{{{cp:x}}}")?,
            }
        }
        write!(f, ")")
    }
}

impl fmt::Display for PyStr {
    /// Lossy: a surrogate prints as U+FFFD.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.to_string_lossy())
    }
}
