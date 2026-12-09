//! The parser state and the scanning helpers of `_parser.py`: `skip_chars`, `skip_until`, `skip_comment`,
//! `skip_comments_and_array_ws` and `suffixed_err`.
//!
//! # Recursion depth
//!
//! `tomllib` is recursive Python: a document nested deeper than the interpreter's limit (1000 frames) ends in a
//! `RecursionError`, and which documents those are depends on how many Python frames each construct uses. Every
//! Python function of `_parser.py` and `_re.py` that has a counterpart here counts one frame while it runs
//! ([`Parser::frame`]), and a call to a function that needs no function of its own here is counted as the frame it
//! would take ([`Parser::touch`]). Python 3.12 raises when a call would make the stack deeper than 1000 frames
//! (the frames of the caller of `loads` included). The Rust stack stays shallow: the deepest recursion here is
//! about as many calls as Python's 1000 frames.

use crate::error::{LoadError, Res};
use crate::flags::Flags;
use crate::pyrepr::repr_char;
use crate::value::Table;

/// `sys.getrecursionlimit()` of Python 3.12.
pub const RECURSION_LIMIT: usize = 1000;

/// `ILLEGAL_BASIC_STR_CHARS` (also `ILLEGAL_LITERAL_STR_CHARS` and `ILLEGAL_COMMENT_CHARS`): ASCII control
/// characters and DEL, except the tab.
pub(crate) fn illegal_basic(c: char) -> bool {
    (u32::from(c) < 32 && c != '\t') || c == '\u{7f}'
}

/// `ILLEGAL_MULTILINE_BASIC_STR_CHARS` (also the literal one): the same, except the newline too.
pub(crate) fn illegal_multiline(c: char) -> bool {
    (u32::from(c) < 32 && c != '\t' && c != '\n') || c == '\u{7f}'
}

/// `TOML_WS`.
pub(crate) fn is_ws(c: char) -> bool {
    c == ' ' || c == '\t'
}

/// `TOML_WS_AND_NEWLINE`.
pub(crate) fn is_ws_nl(c: char) -> bool {
    c == ' ' || c == '\t' || c == '\n'
}

/// `BARE_KEY_CHARS`.
pub(crate) fn is_bare_key(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '-' || c == '_'
}

/// The state of one `loads`: `src`, the parsed data and its flags, and the count of Python frames.
pub(crate) struct Parser {
    /// The document, code point by code point (positions are indexes, like Python's).
    pub src: Vec<char>,
    /// The Python frames in use now.
    depth: usize,
    /// `out.data.dict`.
    pub root: Table,
    /// `out.flags`.
    pub flags: Flags,
}

impl Parser {
    pub(crate) fn new(src: Vec<char>, caller_frames: usize) -> Self {
        Self {
            src,
            depth: caller_frames,
            root: Table::new(),
            flags: Flags::new(),
        }
    }

    /// The Python frames in use now.
    pub(crate) fn depth(&self) -> usize {
        self.depth
    }

    pub(crate) fn set_depth(&mut self, depth: usize) {
        self.depth = depth;
    }

    pub(crate) fn add_depth(&mut self, n: usize) {
        self.depth += n;
    }

    pub(crate) fn sub_depth(&mut self, n: usize) {
        self.depth = self.depth.saturating_sub(n);
    }

    /// `out.data.dict`.
    pub(crate) fn into_root(self) -> Table {
        self.root
    }

    /// Runs `f` as the body of a Python function: one more frame.
    pub(crate) fn frame<T>(&mut self, f: impl FnOnce(&mut Self) -> Res<T>) -> Res<T> {
        self.touch()?;
        self.depth += 1;
        let r = f(self);
        self.depth -= 1;
        r
    }

    /// A call of a Python function that has no function of its own here: `RecursionError` if the call would be
    /// the 1001st frame.
    pub(crate) fn touch(&self) -> Res<()> {
        if self.depth + 1 > RECURSION_LIMIT {
            Err(LoadError::recursion())
        } else {
            Ok(())
        }
    }

    /// `src[pos]`, or `None` for `IndexError`.
    pub(crate) fn at(&self, pos: usize) -> Option<char> {
        self.src.get(pos).copied()
    }

    /// `src.startswith(prefix, pos)`.
    pub(crate) fn starts_with(&self, prefix: &str, pos: usize) -> bool {
        let mut p = pos;
        for c in prefix.chars() {
            if self.src.get(p) != Some(&c) {
                return false;
            }
            p += 1;
        }
        true
    }

    /// `src[start:end]`.
    pub(crate) fn slice(&self, start: usize, end: usize) -> String {
        let end = end.min(self.src.len());
        self.src.get(start..end).unwrap_or(&[]).iter().collect()
    }

    /// `suffixed_err(src, pos, msg)`: the exception, a `RecursionError` if the two calls it makes (`suffixed_err`
    /// and its `coord_repr`) do not fit.
    pub(crate) fn err(&self, pos: usize, msg: &str) -> LoadError {
        if self.depth + 2 > RECURSION_LIMIT {
            return LoadError::recursion();
        }
        LoadError::Decode(format!("{msg} (at {})", self.coord_repr(pos)))
    }

    /// `coord_repr`: `end of document` or `line L, column C`.
    fn coord_repr(&self, pos: usize) -> String {
        if pos >= self.src.len() {
            return "end of document".to_owned();
        }
        let before = self.src.get(..pos).unwrap_or(&[]);
        let line = before.iter().filter(|c| **c == '\n').count() + 1;
        let column = if line == 1 {
            pos + 1
        } else {
            let last_newline = before.iter().rposition(|c| *c == '\n').unwrap_or(0);
            pos - last_newline
        };
        format!("line {line}, column {column}")
    }

    /// `skip_chars(src, pos, chars)`.
    pub(crate) fn skip_chars(&self, pos: usize, chars: fn(char) -> bool) -> Res<usize> {
        self.touch()?;
        let mut p = pos;
        while self.at(p).is_some_and(chars) {
            p += 1;
        }
        Ok(p)
    }

    /// `skip_until(src, pos, expect, error_on=..., error_on_eof=...)`.
    pub(crate) fn skip_until(
        &mut self,
        pos: usize,
        expect: &str,
        error_on: fn(char) -> bool,
        error_on_eof: bool,
    ) -> Res<usize> {
        self.frame(|p| {
            let found = (pos..=p.src.len()).find(|i| p.starts_with(expect, *i));
            let new_pos = match found {
                Some(i) => i,
                None => {
                    let end = p.src.len();
                    if error_on_eof {
                        return Err(p.err(
                            end,
                            &format!("Expected {}", crate::pyrepr::repr_str(expect)),
                        ));
                    }
                    end
                }
            };
            let bad = (pos..new_pos).find(|i| p.at(*i).is_some_and(error_on));
            if let Some(i) = bad {
                let c = p.at(i).unwrap_or('\0');
                return Err(p.err(i, &format!("Found invalid character {}", repr_char(c))));
            }
            Ok(new_pos)
        })
    }

    /// `skip_comment(src, pos)`.
    pub(crate) fn skip_comment(&mut self, pos: usize) -> Res<usize> {
        self.frame(|p| {
            if p.at(pos) == Some('#') {
                return p.skip_until(pos + 1, "\n", illegal_basic, false);
            }
            Ok(pos)
        })
    }

    /// `skip_comments_and_array_ws(src, pos)`.
    pub(crate) fn skip_comments_and_array_ws(&mut self, pos: usize) -> Res<usize> {
        self.frame(|p| {
            let mut pos = pos;
            loop {
                let before = pos;
                pos = p.skip_chars(pos, is_ws_nl)?;
                pos = p.skip_comment(pos)?;
                if pos == before {
                    return Ok(pos);
                }
            }
        })
    }
}
