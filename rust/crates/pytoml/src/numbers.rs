//! `RE_NUMBER` and `match_to_number` of `_re.py`: integers (`int(text, 0)`) and floats (`float(text)`).

use pyjson::{MAX_INT_DIGITS, PyInt};

use crate::error::LoadError;

/// What `RE_NUMBER` matched.
pub(crate) struct NumberMatch {
    /// The position after the match.
    pub end: usize,
    /// Whether the group `floatpart` is not empty (a fraction or an exponent): the text is a float.
    pub float: bool,
}

fn at_digit(src: &[char], pos: usize, radix: u32) -> bool {
    src.get(pos)
        .is_some_and(|c| c.is_ascii() && c.is_digit(radix))
}

/// `[d](?:_?[d])*` at `pos`, if `[d]` matches there: the position after it.
fn digits(src: &[char], pos: usize, radix: u32) -> Option<usize> {
    if !at_digit(src, pos, radix) {
        return None;
    }
    let mut p = pos + 1;
    loop {
        if at_digit(src, p, radix) {
            p += 1;
        } else if src.get(p) == Some(&'_') && at_digit(src, p + 1, radix) {
            p += 2;
        } else {
            return Some(p);
        }
    }
}

/// `RE_NUMBER.match(src, pos)`.
pub(crate) fn match_number(src: &[char], pos: usize) -> Option<NumberMatch> {
    // 0 (?: x[hex...] | b[01...] | o[0-7...] )
    if src.get(pos) == Some(&'0') {
        let radix = match src.get(pos + 1) {
            Some('x') => 16,
            Some('b') => 2,
            Some('o') => 8,
            _ => 0,
        };
        if radix != 0
            && let Some(end) = digits(src, pos + 2, radix)
        {
            return Some(NumberMatch { end, float: false });
        }
    }
    // [+-]? (?: 0 | [1-9](?:_?[0-9])* ) floatpart
    let mut p = pos;
    if matches!(src.get(p), Some('+' | '-')) {
        p += 1;
    }
    p = match src.get(p) {
        Some('0') => p + 1,
        Some('1'..='9') => digits(src, p, 10)?,
        _ => return None,
    };
    let mut float = false;
    if src.get(p) == Some(&'.')
        && let Some(end) = digits(src, p + 1, 10)
    {
        p = end;
        float = true;
    }
    if matches!(src.get(p), Some('e' | 'E')) {
        let mut q = p + 1;
        if matches!(src.get(q), Some('+' | '-')) {
            q += 1;
        }
        if let Some(end) = digits(src, q, 10) {
            p = end;
            float = true;
        }
    }
    Some(NumberMatch { end: p, float })
}

/// `float(text)` of a matched float literal (digits, one `_` between digits, sign, `.`, exponent). Rust's parser
/// rounds correctly as Python's does; `1e400` is `inf` in both.
pub(crate) fn parse_float(text: &str) -> f64 {
    let clean: String = text.chars().filter(|c| *c != '_').collect();
    clean.parse().unwrap_or(f64::NAN)
}

/// `float("inf")`, `float("-nan")` ...: the special values of `parse_value`.
pub(crate) fn special_float(text: &str) -> f64 {
    let magnitude = if text.ends_with("inf") {
        f64::INFINITY
    } else {
        f64::NAN
    };
    if text.starts_with('-') {
        -magnitude
    } else {
        magnitude
    }
}

/// `int(text, 0)` of a matched integer literal.
///
/// # Errors
/// `ValueError` for more than 4300 decimal digits (CPython's limit on `int(str)`; it counts the digits, not the
/// underscores, and applies to decimal literals only: `0x`, `0o` and `0b` have no limit).
pub(crate) fn parse_int(text: &str) -> Result<PyInt, LoadError> {
    let (negative, body) = match text.as_bytes().first() {
        Some(b'-') => (true, &text[1..]),
        Some(b'+') => (false, &text[1..]),
        _ => (false, text),
    };
    let radix = match body.get(..2) {
        Some("0x") => 16,
        Some("0o") => 8,
        Some("0b") => 2,
        _ => 10,
    };
    let digits: String = if radix == 10 { body } else { &body[2..] }
        .chars()
        .filter(|c| *c != '_')
        .collect();
    let decimal = if radix == 10 {
        if digits.len() > MAX_INT_DIGITS {
            return Err(LoadError::Python {
                error_type: "ValueError",
                message: format!(
                    "Exceeds the limit ({MAX_INT_DIGITS} digits) for integer string conversion: value has {} digits; use sys.set_int_max_str_digits() to increase the limit",
                    digits.len()
                ),
            });
        }
        digits
    } else {
        power_of_two_to_decimal(&digits, radix)
    };
    let signed = if negative && decimal != "0" {
        format!("-{decimal}")
    } else {
        decimal
    };
    PyInt::from_decimal(&signed).ok_or_else(|| LoadError::Python {
        error_type: "ValueError",
        message: format!("invalid literal for int() with base 0: {text:?}"),
    })
}

/// The decimal digits of the integer written with `radix` 2, 8 or 16 digits (no underscores): the bits go into
/// 32-bit limbs, which are divided by 10^9 until nothing is left.
fn power_of_two_to_decimal(digits: &str, radix: u32) -> String {
    let bits_per_digit = radix.trailing_zeros() as usize;
    let mut limbs: Vec<u32> = Vec::new();
    for (i, c) in digits.chars().rev().enumerate() {
        let d = c.to_digit(radix).unwrap_or(0);
        let bit = i * bits_per_digit;
        let (word, shift) = (bit / 32, bit % 32);
        if limbs.len() <= word + 1 {
            limbs.resize(word + 2, 0);
        }
        let wide = u64::from(d) << shift;
        limbs[word] |= (wide & 0xFFFF_FFFF) as u32;
        limbs[word + 1] |= (wide >> 32) as u32;
    }
    while limbs.last() == Some(&0) {
        limbs.pop();
    }
    if limbs.is_empty() {
        return "0".to_owned();
    }
    let mut chunks: Vec<u32> = Vec::new();
    while !limbs.is_empty() {
        let mut rem: u64 = 0;
        for limb in limbs.iter_mut().rev() {
            let cur = (rem << 32) | u64::from(*limb);
            *limb = (cur / 1_000_000_000) as u32;
            rem = cur % 1_000_000_000;
        }
        chunks.push(rem as u32);
        while limbs.last() == Some(&0) {
            limbs.pop();
        }
    }
    let mut out = String::new();
    for (i, chunk) in chunks.iter().rev().enumerate() {
        if i == 0 {
            out.push_str(&chunk.to_string());
        } else {
            out.push_str(&format!("{chunk:09}"));
        }
    }
    out
}
