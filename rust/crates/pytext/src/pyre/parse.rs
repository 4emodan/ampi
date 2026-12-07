//! A parser for Python 3.12's `re` syntax (a port of the grammar of `re/_parser.py`) into a small tree.
//!
//! It accepts what Python accepts, refuses what Python refuses (`ErrorKind::Syntax`, same reasons), and refuses
//! with `ErrorKind::Unsupported` what Python accepts but the translation cannot reproduce: `(?x)` verbose,
//! `(?a)`, scoped inline flags `(?i:...)`, possessive quantifiers, atomic groups, conditionals `(?(1)a|b)`
//! and `\N{NAME}`.

use super::error::{ErrorKind, PyReError};
use super::flags::Flags;

/// `_sre.MAXREPEAT` on 64-bit CPython: the count that means "no upper bound" and is itself refused.
pub const MAXREPEAT: u64 = 4_294_967_295;
/// `_sre` `MAXGROUPS` is far larger; a pattern with more groups than this is refused as unsupported.
const MAX_GROUPS: usize = 1000;
/// Nesting of groups the parser (and the translator) recurse into.
const MAX_DEPTH: usize = 150;

/// Which of `\d \s \w` (or a negation) a class item is.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Category {
    /// `\d`
    Digit,
    /// `\D`
    NotDigit,
    /// `\s`
    Space,
    /// `\S`
    NotSpace,
    /// `\w`
    Word,
    /// `\W`
    NotWord,
}

/// One item of a `[...]` set.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClassItem {
    /// A code point.
    Lit(u32),
    /// An inclusive range.
    Range(u32, u32),
    /// `\d \D \s \S \w \W`.
    Cat(Category),
}

/// The parsed pattern.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Node {
    /// Matches the empty string.
    Empty,
    /// One code point (may be a surrogate, which no `&str` contains).
    Lit(u32),
    /// `.`
    Any,
    /// A set, or `\d`-style category on its own (a set of one category item).
    Set {
        /// `[^...]`
        negate: bool,
        /// The items.
        items: Vec<ClassItem>,
    },
    /// A sequence.
    Cat(Vec<Node>),
    /// Alternatives, at least two.
    Alt(Vec<Node>),
    /// `( )` (capturing, `index` set) or `(?: )`.
    Group {
        /// Group number for a capturing group.
        index: Option<usize>,
        /// The content.
        node: Box<Node>,
    },
    /// `* + ? {m,n}`, greedy or lazy.
    Repeat {
        /// What repeats.
        node: Box<Node>,
        /// Lower bound.
        min: u64,
        /// Upper bound; `None` is unbounded.
        max: Option<u64>,
        /// A `?` followed the quantifier.
        lazy: bool,
    },
    /// `^`
    Begin,
    /// `$`
    End,
    /// `\A`
    BeginString,
    /// `\Z`
    EndString,
    /// `\b`
    WordBoundary,
    /// `\B`
    NotWordBoundary,
    /// `(?= ) (?! ) (?<= ) (?<! )`
    Look {
        /// Lookbehind.
        behind: bool,
        /// Negative.
        negate: bool,
        /// The content.
        node: Box<Node>,
    },
    /// `\1`, `(?P=name)`
    Backref(usize),
}

/// The result of parsing.
#[derive(Debug, Clone)]
pub struct Parsed {
    /// The tree.
    pub node: Node,
    /// Number of capturing groups.
    pub groups: usize,
    /// `(name, group number)` of the named groups.
    pub names: Vec<(String, usize)>,
    /// Flags set by a leading `(?imsu)`.
    pub inline_flags: Flags,
    /// Length of the shortest possible match, in code points.
    pub min_width: u64,
}

type Width = (u64, u64);

struct Parser {
    src: Vec<char>,
    pos: usize,
    /// Capturing groups opened so far.
    groups: usize,
    names: Vec<(String, usize)>,
    /// Width of each closed group, index = group number (index 0 unused); `None` while open.
    widths: Vec<Option<Width>>,
    /// Group count when the outermost lookbehind started, while inside one.
    lookbehind_groups: Option<usize>,
    inline_flags: Flags,
}

fn syntax(msg: impl Into<String>, pos: usize) -> PyReError {
    PyReError::new(ErrorKind::Syntax, msg).at(pos)
}

fn unsupported(msg: impl Into<String>, pos: usize) -> PyReError {
    PyReError::new(ErrorKind::Unsupported, msg).at(pos)
}

/// Parses `pattern`.
///
/// # Errors
/// `ErrorKind::Syntax` where Python raises `re.error`, `ErrorKind::Unsupported` for the constructs listed in
/// the module documentation.
pub fn parse(pattern: &str) -> Result<Parsed, PyReError> {
    let mut p = Parser {
        src: pattern.chars().collect(),
        pos: 0,
        groups: 0,
        names: Vec::new(),
        widths: vec![Some((0, 0))],
        lookbehind_groups: None,
        inline_flags: Flags::NONE,
    };
    let node = p.parse_alternation(0, true)?;
    if p.pos < p.src.len() {
        // only a ")" stops a top-level alternation early
        return Err(syntax("unbalanced parenthesis", p.pos));
    }
    check_empty_loops(&node, &p.widths)?;
    let (min_width, _) = node_width(&node, &p.widths, 0)?;
    Ok(Parsed {
        node,
        groups: p.groups,
        names: p.names,
        inline_flags: p.inline_flags,
        min_width,
    })
}

fn is_octal(c: char) -> bool {
    ('0'..='7').contains(&c)
}

fn is_ascii_digit(c: char) -> bool {
    c.is_ascii_digit()
}

impl Parser {
    fn peek(&self) -> Option<char> {
        self.src.get(self.pos).copied()
    }

    fn bump(&mut self) -> Option<char> {
        let c = self.peek();
        if c.is_some() {
            self.pos += 1;
        }
        c
    }

    fn eat(&mut self, c: char) -> bool {
        if self.peek() == Some(c) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    /// `_parse_sub`: branches separated by `|`, up to a `)` or the end.
    fn parse_alternation(&mut self, depth: usize, top: bool) -> Result<Node, PyReError> {
        if depth > MAX_DEPTH {
            return Err(unsupported("pattern nests groups too deeply", self.pos));
        }
        let mut branches = vec![self.parse_branch(depth, top)?];
        while self.eat('|') {
            branches.push(self.parse_branch(depth, false)?);
        }
        Ok(if branches.len() == 1 {
            branches.pop().unwrap_or(Node::Empty)
        } else {
            Node::Alt(branches)
        })
    }

    /// `_parse`: one branch up to `|`, `)` or the end.
    fn parse_branch(&mut self, depth: usize, first: bool) -> Result<Node, PyReError> {
        let mut items: Vec<Node> = Vec::new();
        while let Some(this) = self.peek() {
            if this == '|' || this == ')' {
                break;
            }
            self.pos += 1;
            match this {
                '\\' => {
                    let node = self.parse_escape(false)?;
                    items.push(node);
                }
                '[' => {
                    let node = self.parse_set()?;
                    items.push(node);
                }
                '*' | '+' | '?' | '{' => self.parse_repeat(this, &mut items)?,
                '.' => items.push(Node::Any),
                '^' => items.push(Node::Begin),
                '$' => items.push(Node::End),
                '(' => {
                    let first_here = first && items.is_empty();
                    if let Some(node) = self.parse_group(depth, first_here)? {
                        items.push(node);
                    }
                }
                c => items.push(Node::Lit(u32::from(c))),
            }
        }
        Ok(match items.len() {
            0 => Node::Empty,
            1 => items.pop().unwrap_or(Node::Empty),
            _ => Node::Cat(items),
        })
    }

    fn parse_repeat(&mut self, this: char, items: &mut Vec<Node>) -> Result<(), PyReError> {
        let here = self.pos - 1;
        let (min, max): (u64, Option<u64>) = match this {
            '?' => (0, Some(1)),
            '*' => (0, None),
            '+' => (1, None),
            _ => {
                // "{"
                if self.peek() == Some('}') {
                    items.push(Node::Lit(u32::from('{')));
                    return Ok(());
                }
                let save = self.pos;
                let mut lo = String::new();
                while let Some(c) = self.peek().filter(|&c| is_ascii_digit(c)) {
                    lo.push(c);
                    self.pos += 1;
                }
                let hi = if self.eat(',') {
                    let mut hi = String::new();
                    while let Some(c) = self.peek().filter(|&c| is_ascii_digit(c)) {
                        hi.push(c);
                        self.pos += 1;
                    }
                    hi
                } else {
                    lo.clone()
                };
                if !self.eat('}') {
                    items.push(Node::Lit(u32::from('{')));
                    self.pos = save;
                    return Ok(());
                }
                let mut min = 0u64;
                let mut max = None;
                if !lo.is_empty() {
                    min = parse_count(&lo, here)?;
                }
                if !hi.is_empty() {
                    let m = parse_count(&hi, here)?;
                    if m < min {
                        // `source.tell() - here`: the position after the `{`
                        return Err(syntax("min repeat greater than max repeat", here + 1));
                    }
                    max = Some(m);
                }
                (min, max)
            }
        };
        let Some(item) = items.last() else {
            return Err(syntax("nothing to repeat", here));
        };
        match item {
            Node::Begin
            | Node::End
            | Node::BeginString
            | Node::EndString
            | Node::WordBoundary
            | Node::NotWordBoundary => {
                return Err(syntax("nothing to repeat", here));
            }
            Node::Repeat { .. } => return Err(syntax("multiple repeat", here)),
            _ => {}
        }
        let lazy = self.eat('?');
        if !lazy && self.peek() == Some('+') {
            return Err(unsupported(
                "possessive quantifiers are not translated",
                self.pos,
            ));
        }
        let node = items.pop().unwrap_or(Node::Empty);
        // `(?:x)*` repeats x itself
        let node = match node {
            Node::Group { index: None, node } => *node,
            other => other,
        };
        items.push(Node::Repeat {
            node: Box::new(node),
            min,
            max,
            lazy,
        });
        Ok(())
    }

    /// `(` already consumed. `None` for a construct that adds no node (flags, comments).
    fn parse_group(&mut self, depth: usize, first: bool) -> Result<Option<Node>, PyReError> {
        let start = self.pos - 1;
        let mut capture = true;
        let mut name: Option<String> = None;
        if self.eat('?') {
            let Some(ch) = self.bump() else {
                return Err(syntax("unexpected end of pattern", self.pos));
            };
            match ch {
                'P' => {
                    if self.eat('<') {
                        let n = self.get_until('>', "group name")?;
                        check_identifier(&n, self.pos)?;
                        name = Some(n);
                    } else if self.eat('=') {
                        let n = self.get_until(')', "group name")?;
                        check_identifier(&n, self.pos)?;
                        let Some(&(_, gid)) = self.names.iter().find(|(k, _)| *k == n) else {
                            return Err(syntax(format!("unknown group name {n:?}"), self.pos));
                        };
                        self.check_group(gid)?;
                        return Ok(Some(Node::Backref(gid)));
                    } else {
                        let Some(c) = self.bump() else {
                            return Err(syntax("unexpected end of pattern", self.pos));
                        };
                        // `source.error(msg, len(char) + 2)`: the position of the `?`
                        return Err(syntax(
                            format!("unknown extension ?P{c}"),
                            self.pos.saturating_sub(3),
                        ));
                    }
                }
                ':' => capture = false,
                '#' => {
                    loop {
                        match self.bump() {
                            None => return Err(syntax("missing ), unterminated comment", start)),
                            Some(')') => break,
                            // the tokenizer reads a backslash and the next character as one token, so `\)` does
                            // not end the comment (sre_parse.Tokenizer.__next)
                            Some('\\') => {
                                if self.bump().is_none() {
                                    return Err(syntax("bad escape (end of pattern)", self.pos));
                                }
                            }
                            Some(_) => {}
                        }
                    }
                    return Ok(None);
                }
                '=' | '!' | '<' => return self.parse_look(ch, depth, start).map(Some),
                '(' => {
                    return Err(unsupported(
                        "conditional groups (?(id)yes|no) are not translated",
                        start,
                    ));
                }
                '>' => return Err(unsupported("atomic groups are not translated", start)),
                c if "aiLmsux-".contains(c) => {
                    return self.parse_inline_flags(c, first, start);
                }
                c => {
                    // `source.error(msg, len(char) + 1)`: the position of the `?`
                    return Err(syntax(
                        format!("unknown extension ?{c}"),
                        self.pos.saturating_sub(2),
                    ));
                }
            }
        }
        let index = if capture {
            if self.groups >= MAX_GROUPS {
                return Err(unsupported("too many groups", start));
            }
            self.groups += 1;
            let gid = self.groups;
            self.widths.push(None);
            if let Some(n) = name {
                if let Some((_, old)) = self.names.iter().find(|(k, _)| *k == n) {
                    return Err(syntax(
                        format!("redefinition of group name {n:?} as group {gid}; was group {old}"),
                        start,
                    ));
                }
                self.names.push((n, gid));
            }
            Some(gid)
        } else {
            None
        };
        let inner = self.parse_alternation(depth + 1, false)?;
        if !self.eat(')') {
            return Err(syntax("missing ), unterminated subpattern", start));
        }
        if let Some(gid) = index {
            let w = self.width(&inner, start)?;
            if let Some(slot) = self.widths.get_mut(gid) {
                *slot = Some(w);
            }
        }
        Ok(Some(Node::Group {
            index,
            node: Box::new(inner),
        }))
    }

    fn parse_look(&mut self, ch: char, depth: usize, start: usize) -> Result<Node, PyReError> {
        let mut behind = false;
        let mut kind = ch;
        let outer = self.lookbehind_groups;
        if ch == '<' {
            let Some(c) = self.bump() else {
                return Err(syntax("unexpected end of pattern", self.pos));
            };
            if c != '=' && c != '!' {
                return Err(syntax(
                    format!("unknown extension ?<{c}"),
                    self.pos.saturating_sub(3),
                ));
            }
            kind = c;
            behind = true;
            if outer.is_none() {
                self.lookbehind_groups = Some(self.groups + 1);
            }
        }
        let inner = self.parse_alternation(depth + 1, false)?;
        if behind && outer.is_none() {
            self.lookbehind_groups = None;
        }
        if !self.eat(')') {
            return Err(syntax("missing ), unterminated subpattern", start));
        }
        if behind {
            let (lo, hi) = self.width(&inner, start)?;
            if lo != hi {
                // Python raises it with `error(msg)`, without a position
                return Err(PyReError::new(
                    ErrorKind::Syntax,
                    "look-behind requires fixed-width pattern",
                ));
            }
        }
        Ok(Node::Look {
            behind,
            negate: kind == '!',
            node: Box::new(inner),
        })
    }

    /// `(?flags)` at the very start, or `(?flags:` / `(?-flags:` (not translated).
    fn parse_inline_flags(
        &mut self,
        first_char: char,
        first: bool,
        start: usize,
    ) -> Result<Option<Node>, PyReError> {
        let mut add = String::new();
        let mut c = first_char;
        // letters before an optional "-"
        while c != '-' && c != ')' && c != ':' {
            if !"aiLmsux".contains(c) {
                return Err(syntax(format!("unknown flag {c:?}"), self.pos));
            }
            add.push(c);
            let Some(n) = self.bump() else {
                return Err(syntax("missing -, : or )", self.pos));
            };
            c = n;
        }
        match c {
            ')' => {
                if !first {
                    return Err(syntax(
                        "global flags not at the start of the expression",
                        start,
                    ));
                }
                let mut flags = Flags::NONE;
                for f in add.chars() {
                    match f {
                        'i' => flags = flags | Flags::I,
                        'm' => flags = flags | Flags::M,
                        's' => flags = flags | Flags::S,
                        'u' => {}
                        'L' => {
                            return Err(syntax(
                                "bad inline flags: cannot use 'L' flag with a str pattern",
                                start,
                            ));
                        }
                        _ => {
                            return Err(unsupported(
                                format!("inline flag {f:?} is not translated"),
                                start,
                            ));
                        }
                    }
                }
                self.inline_flags = self.inline_flags | flags;
                Ok(None)
            }
            _ => Err(unsupported(
                "scoped inline flags (?flags:...) are not translated",
                start,
            )),
        }
    }

    /// `getuntil`: text up to `terminator`, which is consumed.
    fn get_until(&mut self, terminator: char, what: &str) -> Result<String, PyReError> {
        let mut s = String::new();
        loop {
            match self.bump() {
                None => {
                    if s.is_empty() {
                        return Err(syntax(format!("missing {what}"), self.pos));
                    }
                    return Err(syntax(
                        format!("missing {terminator}, unterminated name"),
                        self.pos,
                    ));
                }
                Some(c) if c == terminator => {
                    if s.is_empty() {
                        return Err(syntax(format!("missing {what}"), self.pos));
                    }
                    return Ok(s);
                }
                Some(c) => s.push(c),
            }
        }
    }

    /// A backreference to `gid` must name a closed group, and not one inside the current lookbehind.
    fn check_group(&self, gid: usize) -> Result<(), PyReError> {
        if self.widths.get(gid).is_none_or(Option::is_none) {
            return Err(syntax("cannot refer to an open group", self.pos));
        }
        if let Some(lb) = self.lookbehind_groups
            && gid >= lb
        {
            return Err(syntax(
                "cannot refer to group defined in the same lookbehind subpattern",
                self.pos,
            ));
        }
        Ok(())
    }

    /// `\` already consumed. In a set (`in_set`) the rules of `_class_escape` apply.
    fn parse_escape(&mut self, in_set: bool) -> Result<Node, PyReError> {
        let at = self.pos - 1;
        let Some(c) = self.bump() else {
            return Err(syntax("bad escape (end of pattern)", at));
        };
        if !in_set {
            let node = match c {
                'A' => Some(Node::BeginString),
                'b' => Some(Node::WordBoundary),
                'B' => Some(Node::NotWordBoundary),
                'Z' => Some(Node::EndString),
                'd' | 'D' | 's' | 'S' | 'w' | 'W' => Some(Node::Set {
                    negate: false,
                    items: vec![ClassItem::Cat(category_of(c))],
                }),
                _ => None,
            };
            if let Some(n) = node {
                return Ok(n);
            }
        } else if matches!(c, 'd' | 'D' | 's' | 'S' | 'w' | 'W') {
            return Ok(Node::Set {
                negate: false,
                items: vec![ClassItem::Cat(category_of(c))],
            });
        }
        if in_set && c == 'b' {
            return Ok(Node::Lit(8)); // backspace, as in `_class_escape`
        }
        if let Some(cp) = simple_escape(c) {
            return Ok(Node::Lit(cp));
        }
        match c {
            'x' => Ok(Node::Lit(self.hex_escape(2, "x", at)?)),
            'u' => Ok(Node::Lit(self.hex_escape(4, "u", at)?)),
            'U' => {
                let cp = self.hex_escape(8, "U", at)?;
                if cp > 0x10FFFF {
                    return Err(syntax(format!("bad escape \\U{cp:08x}"), at));
                }
                Ok(Node::Lit(cp))
            }
            'N' => Err(unsupported("\\N{...} named escapes are not translated", at)),
            '0' => {
                let mut v = 0u32;
                for _ in 0..2 {
                    match self.peek().filter(|&d| is_octal(d)) {
                        Some(d) => {
                            v = v * 8 + d.to_digit(8).unwrap_or(0);
                            self.pos += 1;
                        }
                        None => break,
                    }
                }
                Ok(Node::Lit(v))
            }
            '1'..='9' => {
                if in_set {
                    if is_octal(c) {
                        let mut v = c.to_digit(8).unwrap_or(0);
                        for _ in 0..2 {
                            match self.peek().filter(|&d| is_octal(d)) {
                                Some(d) => {
                                    v = v * 8 + d.to_digit(8).unwrap_or(0);
                                    self.pos += 1;
                                }
                                None => break,
                            }
                        }
                        if v > 0o377 {
                            return Err(syntax(
                                format!("octal escape value \\{v:o} outside of range 0-0o377"),
                                at,
                            ));
                        }
                        return Ok(Node::Lit(v));
                    }
                    return Err(syntax(format!("bad escape \\{c}"), at));
                }
                let mut digits = String::from(c);
                if let Some(d) = self.peek().filter(|&d| is_ascii_digit(d)) {
                    digits.push(d);
                    self.pos += 1;
                    if is_octal(c)
                        && is_octal(d)
                        && let Some(e) = self.peek().filter(|&e| is_octal(e))
                    {
                        digits.push(e);
                        self.pos += 1;
                        let v = u32::from_str_radix(&digits, 8).unwrap_or(u32::MAX);
                        if v > 0o377 {
                            return Err(syntax(
                                format!("octal escape value \\{digits} outside of range 0-0o377"),
                                at,
                            ));
                        }
                        return Ok(Node::Lit(v));
                    }
                }
                let gid: usize = digits.parse().unwrap_or(usize::MAX);
                if gid <= self.groups {
                    self.check_group(gid)?;
                    return Ok(Node::Backref(gid));
                }
                Err(syntax(format!("invalid group reference {gid}"), at + 1))
            }
            c if c.is_ascii_alphabetic() => Err(syntax(format!("bad escape \\{c}"), at)),
            c => Ok(Node::Lit(u32::from(c))),
        }
    }

    /// Exactly `n` hex digits (after `\x`, `\u`, `\U`).
    fn hex_escape(&mut self, n: usize, letter: &str, at: usize) -> Result<u32, PyReError> {
        let mut v: u64 = 0;
        for _ in 0..n {
            match self.peek().and_then(|d| d.to_digit(16)) {
                Some(d) => {
                    v = v * 16 + u64::from(d);
                    self.pos += 1;
                }
                None => return Err(syntax(format!("incomplete escape \\{letter}"), at)),
            }
        }
        u32::try_from(v).map_err(|_| syntax(format!("bad escape \\{letter}"), at))
    }

    /// `[` already consumed.
    fn parse_set(&mut self) -> Result<Node, PyReError> {
        let here = self.pos - 1;
        let negate = self.eat('^');
        let mut items: Vec<ClassItem> = Vec::new();
        loop {
            let Some(this) = self.bump() else {
                return Err(syntax("unterminated character set", here));
            };
            if this == ']' && !items.is_empty() {
                break;
            }
            let this_start = self.pos - 1;
            let code1 = if this == '\\' {
                self.set_escape()?
            } else {
                SetAtom::Lit(u32::from(this))
            };
            if self.eat('-') {
                let Some(that) = self.bump() else {
                    return Err(syntax("unterminated character set", here));
                };
                if that == ']' {
                    items.push(code1.into_item());
                    items.push(ClassItem::Lit(u32::from('-')));
                    break;
                }
                let that_start = self.pos - 1;
                let code2 = if that == '\\' {
                    self.set_escape()?
                } else {
                    SetAtom::Lit(u32::from(that))
                };
                // `bad character range %s-%s`, the two tokens as written; at the first one
                let bad_range = |p: &Self| {
                    let first: String = p.src[this_start..that_start - 1].iter().collect();
                    let second: String = p.src[that_start..p.pos].iter().collect();
                    syntax(format!("bad character range {first}-{second}"), this_start)
                };
                match (code1, code2) {
                    (SetAtom::Lit(lo), SetAtom::Lit(hi)) => {
                        if hi < lo {
                            return Err(bad_range(self));
                        }
                        items.push(ClassItem::Range(lo, hi));
                    }
                    _ => return Err(bad_range(self)),
                }
            } else {
                items.push(code1.into_item());
            }
        }
        dedup(&mut items);
        // a one-literal set is the literal (as in Python), a negated one stays a set
        if items.len() == 1
            && !negate
            && let Some(ClassItem::Lit(cp)) = items.first()
        {
            return Ok(Node::Lit(*cp));
        }
        Ok(Node::Set { negate, items })
    }

    /// `\` inside a set.
    fn set_escape(&mut self) -> Result<SetAtom, PyReError> {
        let node = self.parse_escape(true)?;
        match node {
            Node::Lit(cp) => Ok(SetAtom::Lit(cp)),
            Node::Set { mut items, .. } => match items.pop() {
                Some(ClassItem::Cat(c)) => Ok(SetAtom::Cat(c)),
                _ => Err(syntax("bad escape in set", self.pos)),
            },
            _ => Err(syntax("bad escape in set", self.pos)),
        }
    }

    /// `getwidth`: the shortest and longest match, in code points (the longest capped at `MAXREPEAT`).
    fn width(&self, node: &Node, at: usize) -> Result<Width, PyReError> {
        node_width(node, &self.widths, at)
    }
}

enum SetAtom {
    Lit(u32),
    Cat(Category),
}

impl SetAtom {
    fn into_item(self) -> ClassItem {
        match self {
            SetAtom::Lit(cp) => ClassItem::Lit(cp),
            SetAtom::Cat(c) => ClassItem::Cat(c),
        }
    }
}

fn dedup(items: &mut Vec<ClassItem>) {
    let mut seen: Vec<ClassItem> = Vec::with_capacity(items.len());
    for it in items.drain(..) {
        if !seen.contains(&it) {
            seen.push(it);
        }
    }
    *items = seen;
}

fn category_of(c: char) -> Category {
    match c {
        'd' => Category::Digit,
        'D' => Category::NotDigit,
        's' => Category::Space,
        'S' => Category::NotSpace,
        'w' => Category::Word,
        _ => Category::NotWord,
    }
}

/// `ESCAPES` of `_parser.py`: `\a \b \f \n \r \t \v \\` (`\b` only inside a set).
fn simple_escape(c: char) -> Option<u32> {
    match c {
        'a' => Some(7),
        'f' => Some(12),
        'n' => Some(10),
        'r' => Some(13),
        't' => Some(9),
        'v' => Some(11),
        '\\' => Some(u32::from('\\')),
        _ => None,
    }
}

/// `repr(name)` of an ASCII str.
fn ascii_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn parse_count(digits: &str, at: usize) -> Result<u64, PyReError> {
    match digits.parse::<u64>() {
        Ok(v) if v < MAXREPEAT => Ok(v),
        _ => Err(syntax("the repetition number is too large", at)),
    }
}

fn check_identifier(name: &str, at: usize) -> Result<(), PyReError> {
    let mut chars = name.chars();
    let ok = match chars.next() {
        Some(c) if c == '_' || c.is_ascii_alphabetic() => {
            chars.all(|c| c == '_' || c.is_ascii_alphanumeric())
        }
        _ => false,
    };
    if ok {
        return Ok(());
    }
    if name.is_ascii() {
        // `source.error(msg, len(name) + 1)`: where the name starts; `%r` of the name
        let start = at.saturating_sub(name.chars().count() + 1);
        Err(syntax(
            format!("bad character in group name {}", ascii_repr(name)),
            start,
        ))
    } else {
        Err(unsupported("non-ASCII group names are not translated", at))
    }
}

/// A capturing group that can match the empty string inside a loop: Python records the empty last iteration
/// (`(a*)*` on `a` gives group 1 = ``), the Rust engines keep the last non-empty one. Refused, not guessed.
fn check_empty_loops(node: &Node, widths: &[Option<Width>]) -> Result<(), PyReError> {
    fn has_nullable_capture(node: &Node, widths: &[Option<Width>]) -> Result<bool, PyReError> {
        Ok(match node {
            Node::Group { index, node: inner } => {
                (index.is_some() && node_width(inner, widths, 0)?.0 == 0)
                    || has_nullable_capture(inner, widths)?
            }
            Node::Cat(v) | Node::Alt(v) => {
                let mut any = false;
                for n in v {
                    any = any || has_nullable_capture(n, widths)?;
                }
                any
            }
            Node::Repeat { node: inner, .. } | Node::Look { node: inner, .. } => {
                has_nullable_capture(inner, widths)?
            }
            _ => false,
        })
    }
    match node {
        Node::Repeat {
            node: inner, max, ..
        } => {
            if max.is_none_or(|m| m > 1) && has_nullable_capture(inner, widths)? {
                return Err(unsupported(
                    "a capturing group that can match empty inside a loop is not translated",
                    0,
                ));
            }
            check_empty_loops(inner, widths)
        }
        Node::Group { node: inner, .. } | Node::Look { node: inner, .. } => {
            check_empty_loops(inner, widths)
        }
        Node::Cat(v) | Node::Alt(v) => v.iter().try_for_each(|n| check_empty_loops(n, widths)),
        _ => Ok(()),
    }
}

/// Shortest and longest match of a node.
pub fn node_width(node: &Node, groups: &[Option<Width>], at: usize) -> Result<Width, PyReError> {
    let cap = MAXREPEAT;
    Ok(match node {
        Node::Empty
        | Node::Begin
        | Node::End
        | Node::BeginString
        | Node::EndString
        | Node::WordBoundary
        | Node::NotWordBoundary
        | Node::Look { .. } => (0, 0),
        Node::Lit(_) | Node::Any | Node::Set { .. } => (1, 1),
        Node::Cat(v) => {
            let (mut lo, mut hi) = (0u64, 0u64);
            for n in v {
                let (a, b) = node_width(n, groups, at)?;
                lo = lo.saturating_add(a).min(cap);
                hi = hi.saturating_add(b).min(cap);
            }
            (lo, hi)
        }
        Node::Alt(v) => {
            let (mut lo, mut hi) = (cap, 0u64);
            for n in v {
                let (a, b) = node_width(n, groups, at)?;
                lo = lo.min(a);
                hi = hi.max(b);
            }
            (lo, hi)
        }
        Node::Group { node, .. } => node_width(node, groups, at)?,
        Node::Repeat { node, min, max, .. } => {
            let (a, b) = node_width(node, groups, at)?;
            let lo = a.saturating_mul(*min).min(cap);
            let hi = match max {
                Some(m) => b.saturating_mul(*m).min(cap),
                None if b == 0 => 0,
                None => cap,
            };
            (lo, hi)
        }
        Node::Backref(g) => match groups.get(*g) {
            Some(Some(w)) => *w,
            _ => return Err(syntax("cannot refer to an open group", at)),
        },
    })
}
