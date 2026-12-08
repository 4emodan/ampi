//! The ids of the permission buttons (`pm:{pid}:{nonce}:{y|n}`), built and read in one place (design 19.5).
//!
//! A button id travels in the platform's callback data, which Telegram limits to 64 bytes; [`MAX_LEN`] is what the
//! longest id this module can build takes, and a test keeps it under that.

use pytext::{chars, strs};

/// What every id of the permission broker starts with; the bridge routes a tap to the broker by it.
pub const PREFIX: &str = "pm:";

/// The most bytes a callback data may have (Telegram's limit).
pub const LIMIT: usize = 64;

/// Characters of a request's secret (`secrets.token_hex(8)`).
pub const NONCE_LEN: usize = 16;

/// The longest id [`build`] can make: the prefix, 20 digits of a `u64`, the nonce, the answer and three colons...
pub const MAX_LEN: usize = PREFIX.len() + 20 + 1 + NONCE_LEN + 1 + 1;

// (a compile-time check: the longest id fits)
const _: () = assert!(MAX_LEN <= LIMIT);

/// `f"pm:{pid}:{nonce}:{'y' if approve else 'n'}"`.
#[must_use]
pub fn build(pid: u64, nonce: &str, approve: bool) -> String {
    format!("{PREFIX}{pid}:{nonce}:{}", if approve { 'y' } else { 'n' })
}

/// The four parts of `_, raw_id, nonce, answer = data.split(":")`, as they are.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Parts<'a> {
    /// The text that goes through `int()` ([`python_int`]).
    pub raw_id: &'a str,
    /// The request's secret, as sent.
    pub nonce: &'a str,
    /// `y` approves; anything else rejects (Python: `answer == "y"`).
    pub answer: &'a str,
}

/// `data.split(":")` into exactly four parts, the first of which is not looked at (Python's `_`). `None` where Python's
/// unpacking raises `ValueError` (any other number of parts).
#[must_use]
pub fn split(data: &str) -> Option<Parts<'_>> {
    let mut it = data.split(':');
    let (_, raw_id, nonce, answer) = (it.next()?, it.next()?, it.next()?, it.next()?);
    if it.next().is_some() {
        return None;
    }
    Some(Parts {
        raw_id,
        nonce,
        answer,
    })
}

/// What `int(text)` gives for a request id, so far as it matters: whether it is a valid `int` at all, and if so which
/// request it could name.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IntKey {
    /// A valid integer that is the number of a request that may exist (0 to `u64::MAX`).
    Id(u64),
    /// A valid integer that no request can have: negative, or too big. (`pending.get(-1)` finds nothing.)
    Other,
}

/// `int(text)` (base 10) as Python 3.12.3 does it: Unicode white space around the text is dropped, one `+` or `-` may
/// come first, digits may be any Unicode decimal digit (Arabic-Indic, fullwidth, ...), and a single `_` may stand
/// between two digits. `None` is the `ValueError`: nothing else is accepted, and more than 4,300 digits is refused.
#[must_use]
pub fn python_int(text: &str) -> Option<IntKey> {
    let body = strs::strip(text);
    let (negative, digits) = match body.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, body.strip_prefix('+').unwrap_or(body)),
    };
    let mut value: u128 = 0;
    let mut overflow = false;
    let mut count = 0usize;
    let mut after_digit = false;
    for c in digits.chars() {
        if c == '_' {
            if !after_digit {
                return None;
            }
            after_digit = false;
            continue;
        }
        let d = decimal_value(c)?;
        after_digit = true;
        count += 1;
        match value
            .checked_mul(10)
            .and_then(|v| v.checked_add(u128::from(d)))
        {
            Some(v) if !overflow => value = v,
            _ => overflow = true,
        }
    }
    // no digit at all, or an `_` last
    if count == 0 || !after_digit || count > 4300 {
        return None;
    }
    if overflow || (negative && value != 0) {
        return Some(IntKey::Other);
    }
    Some(u64::try_from(value).map_or(IntKey::Other, IntKey::Id))
}

/// The value of a Unicode decimal digit (`unicodedata.decimal`), `None` for anything else. The decimal digits come in
/// runs of ten starting at zero, so the place in the run is the value.
fn decimal_value(c: char) -> Option<u32> {
    if let Some(d) = c.to_digit(10) {
        return Some(d);
    }
    if !chars::isdecimal_char(c) {
        return None;
    }
    let mut start = u32::from(c);
    while start > 0 && char::from_u32(start - 1).is_some_and(chars::isdecimal_char) {
        start -= 1;
    }
    Some((u32::from(c) - start) % 10)
}

/// `secrets.compare_digest(a, b)` for two `str`: `None` is the `TypeError` Python raises when either holds a
/// non-ASCII character; otherwise the same length and bytes, without stopping at the first difference.
#[must_use]
pub fn compare_digest(a: &str, b: &str) -> Option<bool> {
    if !a.is_ascii() || !b.is_ascii() {
        return None;
    }
    if a.len() != b.len() {
        return Some(false);
    }
    Some(
        a.bytes()
            .zip(b.bytes())
            .fold(0u8, |acc, (x, y)| acc | (x ^ y))
            == 0,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ids_are_built_and_read_back() {
        let id = build(7, "0123456789abcdef", true);
        assert_eq!(id, "pm:7:0123456789abcdef:y");
        assert_eq!(
            build(7, "0123456789abcdef", false),
            "pm:7:0123456789abcdef:n"
        );
        let p = split(&id).unwrap();
        assert_eq!(
            (p.raw_id, p.nonce, p.answer),
            ("7", "0123456789abcdef", "y")
        );
        assert!(split("pm:1:2:3:4").is_none());
        assert!(split("pm:1:2").is_none());
        assert!(split("").is_none());
        // Python: any text in the first place, and `a:::` is four (empty) parts
        assert!(split("x:::").is_some());
    }

    #[test]
    fn the_longest_id_fits_telegrams_64_bytes() {
        let longest = build(u64::MAX, &"f".repeat(NONCE_LEN), true);
        assert_eq!(longest.len(), MAX_LEN);
        assert!(longest.len() <= LIMIT, "{} bytes", longest.len());
        // (a request number never gets near that: it counts requests)
        assert!(build(1, &"0".repeat(NONCE_LEN), false).len() <= MAX_LEN);
    }

    #[test]
    fn int_is_pythons() {
        use IntKey::{Id, Other};
        for (text, want) in [
            ("7", Some(Id(7))),
            ("007", Some(Id(7))),
            (" 7 ", Some(Id(7))),
            ("\u{a0}7\u{2003}", Some(Id(7))),
            ("+7", Some(Id(7))),
            ("-0", Some(Id(0))),
            ("-1", Some(Other)),
            ("1_0", Some(Id(10))),
            ("1_000", Some(Id(1000))),
            // Arabic-Indic, fullwidth, mathematical bold digits
            ("\u{661}\u{662}", Some(Id(12))),
            ("\u{ff11}\u{ff10}", Some(Id(10))),
            ("\u{1d7d8}\u{1d7d9}", Some(Id(1))),
            ("\u{1d7ec}9", Some(Id(9))),
            ("18446744073709551615", Some(Id(u64::MAX))),
            ("18446744073709551616", Some(Other)),
            ("99999999999999999999999999999999999999999999", Some(Other)),
            ("", None),
            ("  ", None),
            ("+", None),
            ("-", None),
            ("_1", None),
            ("1_", None),
            ("1__0", None),
            ("1 0", None),
            ("0x10", None),
            ("1e3", None),
            ("1.0", None),
            ("\u{b2}", None), // a superscript two is a digit, not a decimal digit
            ("--1", None),
            ("+-1", None),
            ("1\n", Some(Id(1))),
        ] {
            assert_eq!(python_int(text), want, "{text:?}");
        }
        assert_eq!(python_int(&"1".repeat(4300)), Some(Other));
        assert_eq!(python_int(&"1".repeat(4301)), None);
    }

    #[test]
    fn compare_digest_refuses_non_ascii_like_python() {
        assert_eq!(compare_digest("ab", "ab"), Some(true));
        assert_eq!(compare_digest("ab", "ac"), Some(false));
        assert_eq!(compare_digest("ab", "abc"), Some(false));
        assert_eq!(compare_digest("ab", "\u{e9}b"), None);
        assert_eq!(compare_digest("\u{e9}", "\u{e9}"), None);
    }
}
