//! `repr` of what the error messages of `_parser.py` print: a `str` (`{char!r}`, `{key_stem!r}`, `{expect!r}`)
//! and a key tuple (`{key}`).

use pytext::chars;

/// `repr(s)`: CPython's `unicode_repr` (quote choice, `\x`, `\u`, `\U` for what `str.isprintable` refuses).
pub(crate) fn repr_str(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for c in s.chars() {
        let cp = u32::from(c);
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            _ if c == quote => {
                out.push('\\');
                out.push(quote);
            }
            ' '..='~' => out.push(c),
            _ if cp <= 0x7F => out.push_str(&format!("\\x{cp:02x}")),
            _ if chars::isprintable(cp) => out.push(c),
            _ if cp <= 0xFF => out.push_str(&format!("\\x{cp:02x}")),
            _ if cp <= 0xFFFF => out.push_str(&format!("\\u{cp:04x}")),
            _ => out.push_str(&format!("\\U{cp:08x}")),
        }
    }
    out.push(quote);
    out
}

/// `repr(char)` of a one-character string.
pub(crate) fn repr_char(c: char) -> String {
    let mut buf = [0u8; 4];
    repr_str(c.encode_utf8(&mut buf))
}

/// `str(key)` of a key tuple: `()`, `('a',)`, `('a', 'b')`.
pub(crate) fn repr_key(key: &[String]) -> String {
    let mut out = String::from("(");
    for (i, part) in key.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        out.push_str(&repr_str(part));
    }
    if key.len() == 1 {
        out.push(',');
    }
    out.push(')');
    out
}
