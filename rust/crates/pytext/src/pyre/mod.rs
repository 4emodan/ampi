//! `PyRegex`: a Python 3.12 `re` pattern run by the `regex` crate, or by `fancy-regex` when the pattern needs
//! lookaround, a backreference, `\b`/`\B` or Python's `$`.
//!
//! The pattern source is parsed with Python's grammar ([`parse`]), then written as an explicit pattern for a Rust
//! engine ([`emit`]): classes from Python's own Unicode tables, `re.I` as Python's matcher does it, `$` as Python's
//! `$`. What cannot be translated is an error, never a different regex.
//!
//! Positions that Python reports are code point indices: [`PyMatch::start`] and friends return those, and
//! [`PyMatch::byte_span`] the UTF-8 offsets into the text.

mod class;
mod emit;
mod error;
mod flags;
mod parse;

use std::sync::OnceLock;

pub use class::CharClass;
pub use error::{ErrorKind, PyReError};
pub use flags::Flags;

use emit::{Emitted, Mode};

/// The backtracking limit given to `fancy-regex` (its default).
pub const DEFAULT_BACKTRACK_LIMIT: usize = 1_000_000;

enum Engine {
    Plain(regex::Regex),
    Fancy(fancy_regex::Regex),
}

type Spans = Vec<Option<(usize, usize)>>;

impl Engine {
    fn build(src: &str, fancy: bool, backtrack_limit: usize) -> Result<Engine, PyReError> {
        let engine_err = |e: String| PyReError::new(ErrorKind::Engine, e);
        if fancy {
            fancy_regex::RegexBuilder::new(src)
                .backtrack_limit(backtrack_limit)
                .build()
                .map(Engine::Fancy)
                .map_err(|e| engine_err(e.to_string()))
        } else {
            regex::RegexBuilder::new(src)
                .size_limit(64 << 20)
                .build()
                .map(Engine::Plain)
                .map_err(|e| engine_err(e.to_string()))
        }
    }

    fn captures_at(&self, text: &str, pos: usize) -> Result<Option<Spans>, PyReError> {
        match self {
            Engine::Plain(re) => Ok(re.captures_at(text, pos).map(|caps| {
                caps.iter()
                    .map(|m| m.map(|m| (m.start(), m.end())))
                    .collect()
            })),
            Engine::Fancy(re) => match re.captures_from_pos(text, pos) {
                Ok(c) => Ok(c.map(|caps| {
                    caps.iter()
                        .map(|m| m.map(|m| (m.start(), m.end())))
                        .collect()
                })),
                Err(e) => Err(PyReError::new(ErrorKind::BacktrackLimit, e.to_string())),
            },
        }
    }
}

/// One translated form of the pattern, compiled on first use.
struct Variant {
    emitted: Emitted,
    prefix: &'static str,
    suffix: &'static str,
    cell: OnceLock<Result<Engine, PyReError>>,
}

impl Variant {
    fn new(emitted: Emitted, prefix: &'static str, suffix: &'static str) -> Self {
        Self {
            emitted,
            prefix,
            suffix,
            cell: OnceLock::new(),
        }
    }

    fn engine(&self, limit: usize) -> Result<&Engine, PyReError> {
        let built = self.cell.get_or_init(|| {
            let src = format!("{}{}{}", self.prefix, self.emitted.src, self.suffix);
            Engine::build(&src, self.emitted.fancy, limit)
        });
        built.as_ref().map_err(Clone::clone)
    }
}

/// A compiled Python `re` pattern.
pub struct PyRegex {
    pattern: String,
    flags: Flags,
    groups: usize,
    names: Vec<(String, usize)>,
    min_width: u64,
    limit: usize,
    search: Variant,
    anchored: Variant,
    full: Variant,
}

impl std::fmt::Debug for PyRegex {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("PyRegex")
            .field("pattern", &self.pattern)
            .field("flags", &self.flags)
            .finish()
    }
}

impl PyRegex {
    /// `re.compile(pattern, flags)`.
    ///
    /// # Errors
    /// [`ErrorKind::Syntax`] where Python raises `re.error`; [`ErrorKind::Unsupported`] for what Python accepts
    /// and this cannot translate (see [`parse`]); [`ErrorKind::Engine`] if the Rust engine refuses the result.
    pub fn new(pattern: &str, flags: Flags) -> Result<Self, PyReError> {
        Self::with_backtrack_limit(pattern, flags, DEFAULT_BACKTRACK_LIMIT)
    }

    /// As [`PyRegex::new`] with the flags as Python's integer (`re.I | re.S` is 18).
    ///
    /// # Errors
    /// As [`PyRegex::new`]; `re.L`, `re.A`, `re.X`, `re.T` and `re.DEBUG` are [`ErrorKind::Unsupported`].
    pub fn from_flag_bits(pattern: &str, bits: u32) -> Result<Self, PyReError> {
        Self::new(pattern, Flags::from_bits(bits))
    }

    /// As [`PyRegex::new`], with the step limit `fancy-regex` gets (a runaway pattern then fails with
    /// [`ErrorKind::BacktrackLimit`] instead of hanging).
    ///
    /// # Errors
    /// As [`PyRegex::new`].
    pub fn with_backtrack_limit(
        pattern: &str,
        flags: Flags,
        limit: usize,
    ) -> Result<Self, PyReError> {
        let known = Flags::I | Flags::M | Flags::S | Flags::U;
        let extra = flags.bits() & !known.bits();
        if extra & 4 != 0 {
            return Err(PyReError::new(
                ErrorKind::Syntax,
                "cannot use LOCALE flag with a str pattern",
            ));
        }
        if extra != 0 {
            return Err(PyReError::new(
                ErrorKind::Unsupported,
                format!("flags {extra:#x} (re.A, re.X, re.T, re.DEBUG) are not translated"),
            ));
        }
        let parsed = parse::parse(pattern)?;
        let flags = flags | parsed.inline_flags;
        let min_width = parsed.min_width;
        let search_form = emit::emit(&parsed.node, flags, Mode::Search)?;
        let full_form = emit::emit(&parsed.node, flags, Mode::Full)?;
        let me = Self {
            pattern: pattern.to_owned(),
            flags,
            groups: parsed.groups,
            names: parsed.names,
            min_width,
            limit,
            anchored: Variant::new(search_form.clone(), "\\A(?:", ")"),
            search: Variant::new(search_form, "", ""),
            full: Variant::new(full_form, "\\A(?:", ")\\z"),
        };
        // surface an engine refusal now, for the form every use needs
        me.search.engine(limit)?;
        Ok(me)
    }

    /// The pattern text.
    #[must_use]
    pub fn pattern(&self) -> &str {
        &self.pattern
    }

    /// The flags, including any `(?i)` at the start of the pattern.
    #[must_use]
    pub fn flags(&self) -> Flags {
        self.flags
    }

    /// `re.compile(...).groups`.
    #[must_use]
    pub fn group_count(&self) -> usize {
        self.groups
    }

    /// `re.compile(...).groupindex` lookup.
    #[must_use]
    pub fn group_index(&self, name: &str) -> Option<usize> {
        self.names.iter().find(|(n, _)| n == name).map(|&(_, i)| i)
    }

    /// Whether the pattern needs `fancy-regex` (lookaround, backreference, `\b`, `\B`, or Python's `$`) for
    /// `search`. (`fullmatch` can use the `regex` crate for more patterns.)
    #[must_use]
    pub fn uses_fancy_regex(&self) -> bool {
        self.search.emitted.fancy
    }

    /// The pattern as written for the engine, for `search` (a diagnostic).
    #[must_use]
    pub fn translated(&self) -> &str {
        &self.search.emitted.src
    }

    fn run<'t>(
        &self,
        v: &Variant,
        text: &'t str,
        pos: usize,
    ) -> Result<Option<PyMatch<'t>>, PyReError> {
        let engine = v.engine(self.limit)?;
        Ok(engine
            .captures_at(text, pos)?
            .map(|spans| PyMatch { text, spans }))
    }

    /// `pattern.match(text)`: a match that starts at the beginning of `text`.
    ///
    /// # Errors
    /// [`ErrorKind::BacktrackLimit`] or [`ErrorKind::Engine`].
    pub fn match_<'t>(&self, text: &'t str) -> Result<Option<PyMatch<'t>>, PyReError> {
        self.run(&self.anchored, text, 0)
    }

    /// `pattern.search(text)`.
    ///
    /// # Errors
    /// [`ErrorKind::BacktrackLimit`] or [`ErrorKind::Engine`].
    pub fn search<'t>(&self, text: &'t str) -> Result<Option<PyMatch<'t>>, PyReError> {
        self.run(&self.search, text, 0)
    }

    /// `pattern.fullmatch(text)`.
    ///
    /// # Errors
    /// [`ErrorKind::BacktrackLimit`] or [`ErrorKind::Engine`].
    pub fn fullmatch<'t>(&self, text: &'t str) -> Result<Option<PyMatch<'t>>, PyReError> {
        self.run(&self.full, text, 0)
    }

    /// `pattern.finditer(text)`, collected: the matches, left to right, each starting where the previous
    /// ended or later.
    ///
    /// # Errors
    /// [`ErrorKind::EmptyMatch`] when the pattern can match the empty string; [`ErrorKind::BacktrackLimit`].
    pub fn finditer<'t>(&self, text: &'t str) -> Result<Vec<PyMatch<'t>>, PyReError> {
        self.require_nonempty("finditer")?;
        let mut out = Vec::new();
        let mut pos = 0;
        while pos <= text.len() {
            let Some(m) = self.run(&self.search, text, pos)? else {
                break;
            };
            let end = m.byte_span().1;
            pos = end;
            out.push(m);
        }
        Ok(out)
    }

    /// `pattern.sub(function, text, count)`; `count` 0 means all. The function gets each match.
    ///
    /// # Errors
    /// As [`PyRegex::finditer`].
    pub fn sub_with(
        &self,
        text: &str,
        count: usize,
        mut replace: impl FnMut(&PyMatch<'_>) -> String,
    ) -> Result<String, PyReError> {
        let matches = self.finditer(text)?;
        let mut out = String::with_capacity(text.len());
        let mut last = 0;
        for (n, m) in matches.iter().enumerate() {
            if count != 0 && n >= count {
                break;
            }
            let (s, e) = m.byte_span();
            out.push_str(&text[last..s]);
            out.push_str(&replace(m));
            last = e;
        }
        out.push_str(&text[last..]);
        Ok(out)
    }

    /// `pattern.sub(template, text, count)` with a replacement string: `\g<name>`, `\g<n>`, `\n` (group),
    /// `\\` and the escapes `\a \b \f \n \r \t \v` are expanded as Python does; an unknown escape of an ASCII
    /// letter is an error; an unmatched group is the empty string.
    ///
    /// # Errors
    /// [`ErrorKind::Syntax`] for a bad template; otherwise as [`PyRegex::finditer`].
    pub fn sub(&self, text: &str, template: &str, count: usize) -> Result<String, PyReError> {
        let parts = parse_template(template, self)?;
        self.sub_with(text, count, |m| expand_parts(&parts, m))
    }

    /// `pattern.split(text)` for a pattern without groups (with groups Python also returns them; refused).
    ///
    /// # Errors
    /// [`ErrorKind::Unsupported`] when the pattern has groups; otherwise as [`PyRegex::finditer`].
    pub fn split<'t>(&self, text: &'t str) -> Result<Vec<&'t str>, PyReError> {
        if self.groups > 0 {
            return Err(PyReError::new(
                ErrorKind::Unsupported,
                "split with capturing groups is not translated",
            ));
        }
        let matches = self.finditer(text)?;
        let mut out = Vec::with_capacity(matches.len() + 1);
        let mut last = 0;
        for m in &matches {
            let (s, e) = m.byte_span();
            out.push(&text[last..s]);
            last = e;
        }
        out.push(&text[last..]);
        Ok(out)
    }

    fn require_nonempty(&self, what: &str) -> Result<(), PyReError> {
        if self.min_width == 0 {
            return Err(PyReError::new(
                ErrorKind::EmptyMatch,
                format!("{what} on a pattern that can match the empty string is not translated"),
            ));
        }
        Ok(())
    }
}

/// A match: the text and the span of each group.
#[derive(Debug, Clone)]
pub struct PyMatch<'t> {
    text: &'t str,
    spans: Spans,
}

impl<'t> PyMatch<'t> {
    fn char_index(&self, byte: usize) -> usize {
        self.text.get(..byte).map_or(0, |s| s.chars().count())
    }

    /// `m.start()`, in code points.
    #[must_use]
    pub fn start(&self) -> usize {
        self.char_index(self.byte_span().0)
    }

    /// `m.end()`, in code points.
    #[must_use]
    pub fn end(&self) -> usize {
        self.char_index(self.byte_span().1)
    }

    /// `m.span()`, in code points.
    #[must_use]
    pub fn span(&self) -> (usize, usize) {
        (self.start(), self.end())
    }

    /// The span of the whole match as UTF-8 byte offsets into the text.
    #[must_use]
    pub fn byte_span(&self) -> (usize, usize) {
        self.spans.first().copied().flatten().unwrap_or((0, 0))
    }

    /// `m.group(i)`: the text of group `i` (0 is the whole match), `None` if it did not take part.
    #[must_use]
    pub fn group(&self, i: usize) -> Option<&'t str> {
        let (s, e) = self.spans.get(i).copied().flatten()?;
        self.text.get(s..e)
    }

    /// `m.span(i)` in code points; `None` if the group did not take part.
    #[must_use]
    pub fn group_span(&self, i: usize) -> Option<(usize, usize)> {
        let (s, e) = self.spans.get(i).copied().flatten()?;
        Some((self.char_index(s), self.char_index(e)))
    }

    /// `m.groups()`: groups 1.. (as `None` when they did not take part).
    #[must_use]
    pub fn groups(&self) -> Vec<Option<&'t str>> {
        (1..self.spans.len()).map(|i| self.group(i)).collect()
    }

    /// The whole matched text.
    #[must_use]
    pub fn as_str(&self) -> &'t str {
        self.group(0).unwrap_or("")
    }
}

enum TemplatePart {
    Text(String),
    Group(usize),
}

/// `re._parser.parse_template` for a str template (without the octal forms beyond `\0`).
fn parse_template(template: &str, re: &PyRegex) -> Result<Vec<TemplatePart>, PyReError> {
    let bad = |m: String| PyReError::new(ErrorKind::Syntax, m);
    let chars: Vec<char> = template.chars().collect();
    let mut parts: Vec<TemplatePart> = Vec::new();
    let mut text = String::new();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        i += 1;
        if c != '\\' {
            text.push(c);
            continue;
        }
        let Some(&n) = chars.get(i) else {
            return Err(bad("bad escape (end of pattern)".into()));
        };
        i += 1;
        match n {
            'g' => {
                if chars.get(i) != Some(&'<') {
                    return Err(bad("missing <".into()));
                }
                let close = chars[i..]
                    .iter()
                    .position(|&x| x == '>')
                    .ok_or_else(|| bad("missing >, unterminated name".into()))?;
                let name: String = chars[i + 1..i + close].iter().collect();
                i += close + 1;
                let idx = if let Ok(k) = name.parse::<usize>() {
                    k
                } else {
                    re.group_index(&name)
                        .ok_or_else(|| bad(format!("unknown group name {name:?}")))?
                };
                if idx > re.groups {
                    return Err(bad(format!("invalid group reference {idx}")));
                }
                flush(&mut parts, &mut text);
                parts.push(TemplatePart::Group(idx));
            }
            '0' => text.push('\0'),
            '1'..='9' => {
                let mut digits = String::from(n);
                if let Some(&d) = chars.get(i).filter(|d| d.is_ascii_digit()) {
                    digits.push(d);
                    i += 1;
                }
                let idx: usize = digits.parse().unwrap_or(usize::MAX);
                if idx > re.groups {
                    return Err(bad(format!("invalid group reference {idx}")));
                }
                flush(&mut parts, &mut text);
                parts.push(TemplatePart::Group(idx));
            }
            'a' => text.push('\u{7}'),
            'b' => text.push('\u{8}'),
            'f' => text.push('\u{c}'),
            'n' => text.push('\n'),
            'r' => text.push('\r'),
            't' => text.push('\t'),
            'v' => text.push('\u{b}'),
            '\\' => text.push('\\'),
            c if c.is_ascii_alphabetic() => return Err(bad(format!("bad escape \\{c}"))),
            c => {
                text.push('\\');
                text.push(c);
            }
        }
    }
    flush(&mut parts, &mut text);
    Ok(parts)
}

fn flush(parts: &mut Vec<TemplatePart>, text: &mut String) {
    if !text.is_empty() {
        parts.push(TemplatePart::Text(std::mem::take(text)));
    }
}

fn expand_parts(parts: &[TemplatePart], m: &PyMatch<'_>) -> String {
    let mut out = String::new();
    for p in parts {
        match p {
            TemplatePart::Text(t) => out.push_str(t),
            TemplatePart::Group(i) => out.push_str(m.group(*i).unwrap_or("")),
        }
    }
    out
}
