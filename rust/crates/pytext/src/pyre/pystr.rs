//! `repr(str)` and `str.isidentifier()` as Python 3.12.3 has them, for the messages and checks of the parser.

use super::ident_data::{IDENT_FIRST, IDENT_REST};
use crate::{chars, tables};

/// `str.isidentifier()`.
pub fn is_identifier(s: &str) -> bool {
    let mut chars = s.chars();
    match chars.next() {
        Some(c) if tables::contains(IDENT_FIRST, u32::from(c)) => {
            chars.all(|c| tables::contains(IDENT_REST, u32::from(c)))
        }
        _ => false,
    }
}

/// `repr(s)` of a str: the quote that Python picks, a backslash before the quote and the backslash, `\n`, `\r`,
/// `\t`, and `\x..`, `\u....`, `\U........` for the characters that are not printable.
pub fn repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in s.chars() {
        let cp = u32::from(c);
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            ' '..='~' => out.push(c),
            _ if cp >= 0x80 && chars::isprintable(cp) => out.push(c),
            _ if cp <= 0xff => out.push_str(&format!("\\x{cp:02x}")),
            _ if cp <= 0xffff => out.push_str(&format!("\\u{cp:04x}")),
            _ => out.push_str(&format!("\\U{cp:08x}")),
        }
    }
    out.push(quote);
    out
}
