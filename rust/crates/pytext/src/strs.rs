//! `str` methods with Python 3.12.3 semantics: `strip`, `split`, `splitlines`, `lower`, the `is*` family and
//! `permissions.visible`. All driven by the generated tables (see [`crate::tables`]).

use crate::chars;

/// `s.strip()` with no argument.
#[must_use]
pub fn strip(s: &str) -> &str {
    s.trim_matches(chars::is_strip_space_char)
}

/// `s.lstrip()` with no argument.
#[must_use]
pub fn lstrip(s: &str) -> &str {
    s.trim_start_matches(chars::is_strip_space_char)
}

/// `s.rstrip()` with no argument.
#[must_use]
pub fn rstrip(s: &str) -> &str {
    s.trim_end_matches(chars::is_strip_space_char)
}

/// `s.split()` with no argument: runs of Python whitespace separate the words, nothing empty comes back.
#[must_use]
pub fn split(s: &str) -> Vec<&str> {
    s.split(chars::isspace_char)
        .filter(|w| !w.is_empty())
        .collect()
}

/// `s.splitlines()` (`keepends=False`): breaks at `\n`, `\r`, `\r\n` (one break), `\x0b`, `\x0c`,
/// `\x1c`-`\x1e`, U+0085, U+2028 and U+2029; no empty last line after a final break.
#[must_use]
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut iter = s.char_indices().peekable();
    while let Some((i, c)) = iter.next() {
        if !chars::is_line_break_char(c) {
            continue;
        }
        lines.push(&s[start..i]);
        let mut next = i + c.len_utf8();
        if c == '\r' && matches!(iter.peek(), Some(&(_, '\n'))) {
            iter.next();
            next += 1;
        }
        start = next;
    }
    if start < s.len() {
        lines.push(&s[start..]);
    }
    lines
}

/// `s.lower()`: the full Unicode lower-case mapping (U+0130 becomes `i` + U+0307), with the final-sigma rule.
///
/// The mapping comes from Rust's standard library (Unicode 16.0), which has no table to replace it with here.
/// A code point that Python 3.12.3 (Unicode 15.0.0) does not know yet is left alone, as Python leaves it, so a
/// character added in 16.0 never changes. That is done by lowering the text between such characters
/// separately; the only difference left is the final-sigma context across an unassigned character, which is
/// not worth a table. The test `lower_matches_python_for_every_code_point` pins the rest.
#[must_use]
pub fn lower(s: &str) -> String {
    if !s.chars().any(|c| chars::is_unassigned(u32::from(c))) {
        return s.to_lowercase();
    }
    let mut out = String::with_capacity(s.len());
    let mut run_start = 0;
    for (i, c) in s.char_indices() {
        if chars::is_unassigned(u32::from(c)) {
            out.push_str(&s[run_start..i].to_lowercase());
            out.push(c);
            run_start = i + c.len_utf8();
        }
    }
    out.push_str(&s[run_start..].to_lowercase());
    out
}

fn all_of(s: &str, pred: fn(char) -> bool) -> bool {
    !s.is_empty() && s.chars().all(pred)
}

/// `s.isspace()` (False for the empty string).
#[must_use]
pub fn str_isspace(s: &str) -> bool {
    all_of(s, chars::isspace_char)
}

/// `s.isalpha()`.
#[must_use]
pub fn str_isalpha(s: &str) -> bool {
    all_of(s, chars::isalpha_char)
}

/// `s.isdecimal()`.
#[must_use]
pub fn str_isdecimal(s: &str) -> bool {
    all_of(s, chars::isdecimal_char)
}

/// `s.isdigit()`.
#[must_use]
pub fn str_isdigit(s: &str) -> bool {
    all_of(s, chars::isdigit_char)
}

/// `s.isnumeric()`.
#[must_use]
pub fn str_isnumeric(s: &str) -> bool {
    all_of(s, chars::isnumeric_char)
}

/// `s.isalnum()`.
#[must_use]
pub fn str_isalnum(s: &str) -> bool {
    all_of(s, chars::isalnum_char)
}

/// `s.isprintable()` (True for the empty string).
#[must_use]
pub fn str_isprintable(s: &str) -> bool {
    s.chars().all(chars::isprintable_char)
}

/// `permissions.visible` (`src/assistant_bridge/permissions.py:48`): `\n` and `\t` stay; invisible and
/// direction-changing characters (Cc, Cf, Co, Cn, Zl, Zp, U+FE00..U+FE0F) become `\uXXXX` (lower-case hex, at
/// least four digits, as `f"\\u{ord(ch):04x}"`); everything else stays.
#[must_use]
pub fn visible(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        if c == '\n' || c == '\t' {
            out.push(c);
        } else if chars::is_hidden_for_display(u32::from(c)) {
            out.push_str(&format!("\\u{:04x}", u32::from(c)));
        } else {
            out.push(c);
        }
    }
    out
}
