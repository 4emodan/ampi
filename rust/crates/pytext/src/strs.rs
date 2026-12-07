//! `str` methods with Python 3.12.3 semantics: `strip`, `split`, `splitlines`, `lower`, the `is*` family and
//! `permissions.visible`. All driven by the generated tables (see [`crate::tables`]).

use crate::tables as t;
use crate::{case, chars};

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
/// Each character maps on its own: U+0130 to `i` + U+0307, every other character to [`case::simple_lower`] (Rust's
/// mapping from the standard library, Unicode 16.0, except that a character unassigned in Python's Unicode
/// 15.0.0 stays as it is, as in Python). A capital sigma (U+03A3) becomes `ς` at the end of a word and `σ`
/// otherwise: CPython's `handle_capital_sigma`, the Unicode Final_Sigma condition, evaluated with Python's own
/// `Cased` and `Case_Ignorable` data (the tables `SIGMA_CASED` and `SIGMA_CASE_IGNORABLE`, measured from
/// Python 3.12.3). Rust's `str::to_lowercase` is not used because it applies the same rule with Unicode 16
/// data, and the two differ for characters that changed category between the versions (U+1171E: Mn in 15.0,
/// Mc in 16.0). The test `lower_matches_python_for_every_code_point` pins every code point, alone and in
/// final-sigma contexts.
#[must_use]
pub fn lower(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    for (i, &c) in chars.iter().enumerate() {
        match c {
            '\u{3a3}' => out.push(if final_sigma(&chars, i) {
                '\u{3c2}'
            } else {
                '\u{3c3}'
            }),
            '\u{130}' => out.push_str("i\u{307}"),
            _ => out.push(char::from_u32(case::simple_lower(u32::from(c))).unwrap_or(c)),
        }
    }
    out
}

/// CPython's `handle_capital_sigma`: skipping case-ignorable characters backwards from `i` finds a cased one, and
/// skipping them forwards finds the end of the text or an uncased one.
fn final_sigma(chars: &[char], i: usize) -> bool {
    let ignorable = |c: char| t::contains(t::SIGMA_CASE_IGNORABLE, u32::from(c));
    let cased = |c: char| t::contains(t::SIGMA_CASED, u32::from(c));
    let before = chars
        .get(..i)
        .unwrap_or_default()
        .iter()
        .rev()
        .copied()
        .find(|&c| !ignorable(c));
    if !before.is_some_and(cased) {
        return false;
    }
    let after = chars
        .get(i + 1..)
        .unwrap_or_default()
        .iter()
        .copied()
        .find(|&c| !ignorable(c));
    !after.is_some_and(cased)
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
