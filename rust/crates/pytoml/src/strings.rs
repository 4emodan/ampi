//! Strings of `_parser.py`: `parse_literal_str`, `parse_multiline_str`, `parse_basic_str`,
//! `parse_basic_str_escape`, `parse_hex_char`, `parse_one_line_basic_str`.

use crate::error::Res;
use crate::parser::{Parser, illegal_basic, illegal_multiline, is_ws, is_ws_nl};
use crate::pyrepr::repr_char;

/// `BASIC_STR_ESCAPE_REPLACEMENTS`.
fn simple_escape(c: char) -> Option<char> {
    match c {
        'b' => Some('\u{8}'),
        't' => Some('\t'),
        'n' => Some('\n'),
        'f' => Some('\u{c}'),
        'r' => Some('\r'),
        '"' => Some('"'),
        '\\' => Some('\\'),
        _ => None,
    }
}

impl Parser {
    /// `parse_one_line_basic_str(src, pos)`.
    pub(crate) fn parse_one_line_basic_str(&mut self, pos: usize) -> Res<(usize, String)> {
        self.frame(|p| p.parse_basic_str(pos + 1, false))
    }

    /// `parse_literal_str(src, pos)`.
    pub(crate) fn parse_literal_str(&mut self, pos: usize) -> Res<(usize, String)> {
        self.frame(|p| {
            let start = pos + 1; // skip the starting apostrophe
            let end = p.skip_until(start, "'", illegal_basic, true)?;
            Ok((end + 1, p.slice(start, end)))
        })
    }

    /// `parse_multiline_str(src, pos, literal=...)`.
    pub(crate) fn parse_multiline_str(
        &mut self,
        pos: usize,
        literal: bool,
    ) -> Res<(usize, String)> {
        self.frame(|p| {
            let mut pos = pos + 3;
            if p.starts_with("\n", pos) {
                pos += 1;
            }
            let (delim, mut result);
            if literal {
                delim = '\'';
                let end = p.skip_until(pos, "'''", illegal_multiline, true)?;
                result = p.slice(pos, end);
                pos = end + 3;
            } else {
                delim = '"';
                (pos, result) = p.parse_basic_str(pos, true)?;
            }
            // At most two extra apostrophes or quotes when the end sequence is 4 or 5 characters long.
            if p.at(pos) != Some(delim) {
                return Ok((pos, result));
            }
            pos += 1;
            if p.at(pos) != Some(delim) {
                result.push(delim);
                return Ok((pos, result));
            }
            pos += 1;
            result.push(delim);
            result.push(delim);
            Ok((pos, result))
        })
    }

    /// `parse_basic_str(src, pos, multiline=...)`.
    pub(crate) fn parse_basic_str(&mut self, pos: usize, multiline: bool) -> Res<(usize, String)> {
        self.frame(|p| {
            let error_on: fn(char) -> bool = if multiline {
                illegal_multiline
            } else {
                illegal_basic
            };
            let mut pos = pos;
            let mut result = String::new();
            let mut start = pos;
            loop {
                let Some(c) = p.at(pos) else {
                    return Err(p.err(pos, "Unterminated string"));
                };
                if c == '"' {
                    if !multiline {
                        result.push_str(&p.slice(start, pos));
                        return Ok((pos + 1, result));
                    }
                    if p.starts_with("\"\"\"", pos) {
                        result.push_str(&p.slice(start, pos));
                        return Ok((pos + 3, result));
                    }
                    pos += 1;
                    continue;
                }
                if c == '\\' {
                    result.push_str(&p.slice(start, pos));
                    let (next, parsed) = if multiline {
                        p.frame(|p| p.parse_basic_str_escape(pos, true))?
                    } else {
                        p.parse_basic_str_escape(pos, false)?
                    };
                    pos = next;
                    result.push_str(&parsed);
                    start = pos;
                    continue;
                }
                if error_on(c) {
                    return Err(p.err(pos, &format!("Illegal character {}", repr_char(c))));
                }
                pos += 1;
            }
        })
    }

    /// `parse_basic_str_escape(src, pos, multiline=...)` (for the multiline form the caller is
    /// `parse_basic_str_escape_multiline`, one more frame).
    pub(crate) fn parse_basic_str_escape(
        &mut self,
        pos: usize,
        multiline: bool,
    ) -> Res<(usize, String)> {
        self.frame(|p| {
            let first = p.at(pos);
            let second = p.at(pos + 1);
            let mut pos = pos + 2;
            if multiline && first == Some('\\') && matches!(second, Some(' ' | '\t' | '\n')) {
                // Skip whitespace until the next non-whitespace character or the end of the document. Error if
                // non-whitespace is found before a newline.
                if second != Some('\n') {
                    pos = p.skip_chars(pos, is_ws)?;
                    match p.at(pos) {
                        None => return Ok((pos, String::new())),
                        Some('\n') => {}
                        Some(_) => return Err(p.err(pos, "Unescaped '\\' in a string")),
                    }
                    pos += 1;
                }
                pos = p.skip_chars(pos, is_ws_nl)?;
                return Ok((pos, String::new()));
            }
            if first == Some('\\') && second == Some('u') {
                return p.parse_hex_char(pos, 4);
            }
            if first == Some('\\') && second == Some('U') {
                return p.parse_hex_char(pos, 8);
            }
            match (first, second.and_then(simple_escape)) {
                (Some('\\'), Some(c)) => Ok((pos, c.to_string())),
                _ => Err(p.err(pos, "Unescaped '\\' in a string")),
            }
        })
    }

    /// `parse_hex_char(src, pos, hex_len)`.
    fn parse_hex_char(&mut self, pos: usize, hex_len: usize) -> Res<(usize, String)> {
        self.frame(|p| {
            let hex = p.slice(pos, pos + hex_len);
            if hex.chars().count() != hex_len || !hex.chars().all(|c| c.is_ascii_hexdigit()) {
                return Err(p.err(pos, "Invalid hex value"));
            }
            let pos = pos + hex_len;
            let value = u32::from_str_radix(&hex, 16).unwrap_or(u32::MAX);
            p.touch()?; // is_unicode_scalar_value
            match char::from_u32(value) {
                Some(c) => Ok((pos, c.to_string())),
                None => Err(p.err(pos, "Escaped character is not a Unicode scalar value")),
            }
        })
    }
}
