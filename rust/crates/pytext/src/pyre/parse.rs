//! A parser for Python 3.12's `re` syntax (a port of the grammar of `re/_parser.py`, with the checks of
//! `re/_compiler.py` that can fail) into a small tree.
//!
//! It accepts what Python accepts, refuses what Python refuses (`ErrorKind::Syntax`, with Python's message and
//! position; `Overflow` and `Value` where Python raises `OverflowError` and `ValueError`), and refuses with
//! `ErrorKind::Unsupported` only what is listed in [`super::KNOWN_DIFFERENCES`]. An unsupported construct is
//! noted and parsing goes on, so that a pattern with a syntax error later on still gets Python's error.
//!
//! Python reads the pattern as a stream of tokens (a character, or a backslash and the character after it) and
//! reports a position that is the index of the next token when the error is raised; `Parser::pos` is that index.

use super::error::{ErrorKind, PyReError};
use super::pystr;
use crate::chars;

/// `_sre.MAXREPEAT` on 64-bit CPython: the count that means "no upper bound" and is itself refused.
pub const MAXREPEAT: u64 = 4_294_967_295;
/// `_sre.MAXGROUPS`: a group number from here on is "invalid group reference".
const MAXGROUPS: u128 = 1_073_741_823;
/// A pattern with more groups than this is refused as unsupported.
const MAX_GROUPS: usize = 1000;
/// Nesting of groups the parser (and the translator) recurse into.
const MAX_DEPTH: usize = 150;
/// `MAXWIDTH` of `_parser.py`: `getwidth` never returns more than this.
const MAXWIDTH: u128 = 1 << 64;
/// `MAXCODE` of `_compiler.py`: a look-behind of more than this is "looks too much behind".
const MAXCODE: u128 = 4_294_967_295;
/// Python's limit on the digits of an `int()` of a str (`sys.get_int_max_str_digits()`).
const INT_MAX_STR_DIGITS: usize = 4300;

/// The flag bits of Python 3.12 (`re.T`, `re.I`, ...), as `Flags` has them.
pub const F_T: u32 = 1;
/// `re.I`.
pub const F_I: u32 = 2;
/// `re.L`.
pub const F_L: u32 = 4;
/// `re.M`.
pub const F_M: u32 = 8;
/// `re.S`.
pub const F_S: u32 = 16;
/// `re.U`.
pub const F_U: u32 = 32;
/// `re.X`.
pub const F_X: u32 = 64;
/// `re.DEBUG`.
pub const F_DEBUG: u32 = 128;
/// `re.A`.
pub const F_A: u32 = 256;
const TYPE_FLAGS: u32 = F_A | F_L | F_U;
const GLOBAL_FLAGS: u32 = F_DEBUG | F_T;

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
    /// `(?flags:...)` / `(?-flags:...)`: the flags of Python's `SUBPATTERN` (bits of `F_*`).
    Scoped {
        /// Flags turned on.
        add: u32,
        /// Flags turned off.
        del: u32,
        /// The content.
        node: Box<Node>,
    },
    /// `(?>...)`
    Atomic(Box<Node>),
    /// `* + ? {m,n}`, greedy, lazy (`?`) or possessive (`+`).
    Repeat {
        /// What repeats.
        node: Box<Node>,
        /// Lower bound.
        min: u64,
        /// Upper bound; `None` is unbounded.
        max: Option<u64>,
        /// A `?` followed the quantifier.
        lazy: bool,
        /// A `+` followed the quantifier.
        possessive: bool,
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
    /// `(?(1)yes|no)`: `GROUPREF_EXISTS`
    Cond {
        /// The group whose participation is tested.
        group: usize,
        /// Matched when the group has matched.
        yes: Box<Node>,
        /// Matched when it has not (`None`: the empty string).
        no: Option<Box<Node>>,
    },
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
    /// The flags: those given, and those set by global inline flags (`state.flags`, without the `re.U` that
    /// Python adds to a str pattern).
    pub flags: u32,
    /// Length of the shortest possible match, in code points.
    pub min_width: u64,
}

type Width = (u128, u128);

struct Parser {
    src: Vec<char>,
    pos: usize,
    /// The largest `pos` reached: a lone backslash at the end is an error once the token before it is read.
    hi: usize,
    /// Capturing groups opened so far.
    groups: usize,
    names: Vec<(String, usize)>,
    /// Width of each closed group, index = group number (index 0 unused); `None` while open.
    widths: Vec<Option<Width>>,
    /// Group count when the outermost lookbehind started, while inside one.
    lookbehind_groups: Option<usize>,
    /// `state.flags`.
    flags: u32,
    /// `state.grouprefpos`: the groups named by a conditional, and where, in the order first seen.
    grouprefpos: Vec<(u128, usize)>,
    /// The first construct that Python accepts and this does not translate.
    deferred: Option<PyReError>,
}

fn syntax(msg: impl Into<String>, pos: usize) -> PyReError {
    PyReError::new(ErrorKind::Syntax, msg).at(pos)
}

fn unsupported(msg: impl Into<String>, pos: usize) -> PyReError {
    PyReError::new(ErrorKind::Unsupported, msg).at(pos)
}

/// What `int(digits)` gives, as far as it matters (a value of 2^64 or more is `u64::MAX`), or Python's
/// `ValueError` for a str of more than 4300 digits.
pub(crate) fn py_int(digits: &str) -> Result<u128, PyReError> {
    let n = digits.chars().count();
    if n > INT_MAX_STR_DIGITS {
        return Err(PyReError::new(
            ErrorKind::Value,
            format!(
                "Exceeds the limit ({INT_MAX_STR_DIGITS} digits) for integer string conversion: \
                 value has {n} digits; use sys.set_int_max_str_digits() to increase the limit"
            ),
        ));
    }
    Ok(digits
        .parse::<u128>()
        .unwrap_or(u128::from(u64::MAX))
        .min(u128::from(u64::MAX)))
}

/// Whether the last token of `src` is a lone backslash (a backslash that no character follows).
pub(crate) fn ends_with_lone_backslash(src: &[char]) -> bool {
    // the tokens are read from the left, a backslash taking the character after it
    let mut i = 0;
    while i < src.len() {
        if src[i] == '\\' {
            if i + 1 == src.len() {
                return true;
            }
            i += 2;
        } else {
            i += 1;
        }
    }
    false
}

/// Parses `pattern`, given the flags of the call (`re.compile(pattern, flags)`).
///
/// # Errors
/// `ErrorKind::Syntax` where Python raises `re.error` (`Overflow`, `Value` for its other exceptions),
/// `ErrorKind::Unsupported` for the constructs of [`super::KNOWN_DIFFERENCES`].
pub fn parse(pattern: &str, flags: u32) -> Result<Parsed, PyReError> {
    let src: Vec<char> = pattern.chars().collect();
    let lone = ends_with_lone_backslash(&src).then(|| src.len() - 1);
    let mut p = Parser {
        src,
        pos: 0,
        hi: 0,
        groups: 0,
        names: Vec::new(),
        widths: vec![Some((0, 0))],
        lookbehind_groups: None,
        flags,
        grouprefpos: Vec::new(),
        deferred: None,
    };
    let out = p.run();
    // the tokenizer raises it when the token before the backslash is consumed, over any error raised later
    if let Some(l) = lone
        && p.hi.max(p.pos) >= l
    {
        return Err(syntax("bad escape (end of pattern)", l));
    }
    out
}

fn is_octal(c: char) -> bool {
    ('0'..='7').contains(&c)
}

fn flag_bit(c: char) -> Option<u32> {
    Some(match c {
        'i' => F_I,
        'L' => F_L,
        'm' => F_M,
        's' => F_S,
        'x' => F_X,
        'a' => F_A,
        't' => F_T,
        'u' => F_U,
        _ => return None,
    })
}

/// The flag letter of a one-character token.
fn token_flag(tok: &str) -> Option<u32> {
    let mut it = tok.chars();
    match (it.next(), it.next()) {
        (Some(c), None) => flag_bit(c),
        _ => None,
    }
}

/// What a `(` at the start of a group turned out to be.
enum GroupOut {
    Node(Node),
    /// A comment.
    Nothing,
    /// Global flags: `verbose` has to be read again.
    Global,
}

impl Parser {
    fn peek(&self) -> Option<char> {
        self.src.get(self.pos).copied()
    }

    fn adv(&mut self) {
        self.pos += 1;
        self.hi = self.hi.max(self.pos);
    }

    fn bump(&mut self) -> Option<char> {
        let c = self.peek();
        if c.is_some() {
            self.adv();
        }
        c
    }

    fn eat(&mut self, c: char) -> bool {
        if self.peek() == Some(c) {
            self.adv();
            true
        } else {
            false
        }
    }

    /// `source.get()`: the next token, a character or a backslash and the character after it.
    fn token(&mut self) -> Option<String> {
        let c = self.bump()?;
        let mut tok = String::from(c);
        if c == '\\'
            && let Some(d) = self.bump()
        {
            tok.push(d);
        }
        Some(tok)
    }

    fn defer(&mut self, e: PyReError) {
        if self.deferred.is_none() {
            self.deferred = Some(e);
        }
    }

    fn guard(&self, depth: usize) -> Result<(), PyReError> {
        if depth > MAX_DEPTH {
            return Err(unsupported("pattern nests groups too deeply", self.pos));
        }
        Ok(())
    }

    /// `parse()`: the whole pattern, then the checks that come after the parser (`fix_flags`, an unbalanced
    /// `)`, forward references of conditionals) and those of the compiler.
    fn run(&mut self) -> Result<Parsed, PyReError> {
        let verbose = self.flags & F_X != 0;
        let node = self.parse_alternation(0, true, verbose)?;
        // fix_flags
        if self.flags & F_L != 0 {
            return Err(PyReError::new(
                ErrorKind::Value,
                "cannot use LOCALE flag with a str pattern",
            ));
        }
        if self.flags & F_A != 0 && self.flags & F_U != 0 {
            return Err(PyReError::new(
                ErrorKind::Value,
                "ASCII and UNICODE flags are incompatible",
            ));
        }
        if self.pos < self.src.len() {
            // only a ")" stops a top-level alternation early
            return Err(syntax("unbalanced parenthesis", self.pos));
        }
        let defined = self.groups as u128;
        if let Some(&(g, at)) = self.grouprefpos.iter().find(|&&(g, _)| g > defined) {
            return Err(syntax(format!("invalid group reference {g}"), at));
        }
        // the compiler
        check_lookbehinds(&node, &self.widths)?;
        if let Some(e) = self.deferred.take() {
            return Err(e);
        }
        if self.flags & (F_T | F_DEBUG) != 0 {
            return Err(unsupported(
                "re.T (the template flag, also (?t)) and re.DEBUG are not translated",
                0,
            ));
        }
        check_empty_loops(&node, &self.widths)?;
        let (min_width, _) = node_width(&node, &self.widths, 0)?;
        Ok(Parsed {
            node,
            groups: self.groups,
            names: std::mem::take(&mut self.names),
            flags: self.flags,
            min_width: u64::try_from(min_width).unwrap_or(u64::MAX),
        })
    }

    /// `_parse_sub`: branches separated by `|`, up to a `)` or the end.
    fn parse_alternation(
        &mut self,
        depth: usize,
        top: bool,
        mut verbose: bool,
    ) -> Result<Node, PyReError> {
        self.guard(depth)?;
        let mut branches = vec![self.parse_branch(depth, top, verbose)?];
        while self.eat('|') {
            if top {
                verbose = self.flags & F_X != 0;
            }
            branches.push(self.parse_branch(depth, false, verbose)?);
        }
        Ok(if branches.len() == 1 {
            branches.pop().unwrap_or(Node::Empty)
        } else {
            Node::Alt(branches)
        })
    }

    /// `_parse`: one branch up to `|`, `)` or the end.
    fn parse_branch(
        &mut self,
        depth: usize,
        first: bool,
        mut verbose: bool,
    ) -> Result<Node, PyReError> {
        let mut items: Vec<Node> = Vec::new();
        while let Some(this) = self.peek() {
            if this == '|' || this == ')' {
                break;
            }
            self.adv();
            if verbose {
                if matches!(this, ' ' | '\t' | '\n' | '\r' | '\u{b}' | '\u{c}') {
                    continue;
                }
                if this == '#' {
                    // a comment runs to the end of the line; a backslash and the character after it are one
                    // token, so an escaped newline does not end it
                    loop {
                        match self.bump() {
                            None | Some('\n') => break,
                            Some('\\') => {
                                if self.bump().is_none() {
                                    return Err(syntax(
                                        "bad escape (end of pattern)",
                                        self.pos - 1,
                                    ));
                                }
                            }
                            Some(_) => {}
                        }
                    }
                    continue;
                }
            }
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
                    match self.parse_group(depth, first_here, verbose)? {
                        GroupOut::Node(node) => items.push(node),
                        GroupOut::Nothing => {}
                        GroupOut::Global => verbose = self.flags & F_X != 0,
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
                while let Some(c) = self.peek().filter(char::is_ascii_digit) {
                    lo.push(c);
                    self.adv();
                }
                let hi = if self.eat(',') {
                    let mut hi = String::new();
                    while let Some(c) = self.peek().filter(char::is_ascii_digit) {
                        hi.push(c);
                        self.adv();
                    }
                    hi
                } else {
                    lo.clone()
                };
                if !self.eat('}') {
                    items.push(Node::Lit(u32::from('{')));
                    self.hi = self.hi.max(self.pos);
                    self.pos = save;
                    return Ok(());
                }
                let mut min = 0u64;
                let mut max = None;
                if !lo.is_empty() {
                    min = parse_count(&lo)?;
                }
                if !hi.is_empty() {
                    let m = parse_count(&hi)?;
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
        let possessive = !lazy && self.eat('+');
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
            possessive,
        });
        Ok(())
    }

    /// `(` already consumed.
    fn parse_group(
        &mut self,
        depth: usize,
        first: bool,
        verbose: bool,
    ) -> Result<GroupOut, PyReError> {
        let start = self.pos - 1;
        let mut capture = true;
        let mut atomic = false;
        let mut name: Option<String> = None;
        let (mut add, mut del) = (0u32, 0u32);
        if self.eat('?') {
            let Some(tok) = self.token() else {
                return Err(syntax("unexpected end of pattern", self.pos));
            };
            match tok.as_str() {
                "P" => {
                    if self.eat('<') {
                        let n = self.get_until('>', "group name")?;
                        self.check_group_name(&n, 1)?;
                        name = Some(n);
                    } else if self.eat('=') {
                        let n = self.get_until(')', "group name")?;
                        self.check_group_name(&n, 1)?;
                        let len = n.chars().count();
                        let Some(&(_, gid)) = self.names.iter().find(|(k, _)| *k == n) else {
                            return Err(syntax(
                                format!("unknown group name {}", pystr::repr(&n)),
                                self.pos - (len + 1),
                            ));
                        };
                        self.check_group_ref(gid, len + 1)?;
                        return Ok(GroupOut::Node(Node::Backref(gid)));
                    } else {
                        let Some(c) = self.token() else {
                            return Err(syntax("unexpected end of pattern", self.pos));
                        };
                        // `source.error(msg, len(char) + 2)`
                        return Err(syntax(
                            format!("unknown extension ?P{c}"),
                            self.pos - (c.chars().count() + 2),
                        ));
                    }
                }
                ":" => capture = false,
                "#" => {
                    loop {
                        match self.bump() {
                            None => return Err(syntax("missing ), unterminated comment", start)),
                            Some(')') => break,
                            // a backslash and the next character are one token, so `\)` does not end the
                            // comment
                            Some('\\') => {
                                if self.bump().is_none() {
                                    return Err(syntax(
                                        "bad escape (end of pattern)",
                                        self.pos - 1,
                                    ));
                                }
                            }
                            Some(_) => {}
                        }
                    }
                    return Ok(GroupOut::Nothing);
                }
                "=" | "!" | "<" => {
                    let ch = tok.chars().next().unwrap_or('=');
                    return self
                        .parse_look(ch, depth, start, verbose)
                        .map(GroupOut::Node);
                }
                "(" => return self.parse_cond(depth, start, verbose).map(GroupOut::Node),
                ">" => {
                    capture = false;
                    atomic = true;
                }
                t if t == "-" || token_flag(t).is_some() => {
                    let first_char = t.chars().next().unwrap_or('-');
                    match self.parse_flags(first_char)? {
                        None => {
                            // global flags
                            if !first {
                                return Err(syntax(
                                    "global flags not at the start of the expression",
                                    start,
                                ));
                            }
                            return Ok(GroupOut::Global);
                        }
                        Some((a, d)) => {
                            add = a;
                            del = d;
                            capture = false;
                        }
                    }
                }
                t => {
                    // `source.error(msg, len(char) + 1)`
                    return Err(syntax(
                        format!("unknown extension ?{t}"),
                        self.pos - (t.chars().count() + 1),
                    ));
                }
            }
        }
        let index = if capture {
            self.groups += 1;
            let gid = self.groups;
            self.widths.push(None);
            if self.groups > MAX_GROUPS {
                self.defer(unsupported("too many groups", start));
            }
            if let Some(n) = name {
                if let Some(&(_, old)) = self.names.iter().find(|(k, _)| *k == n) {
                    let len = n.chars().count();
                    return Err(syntax(
                        format!(
                            "redefinition of group name {} as group {gid}; was group {old}",
                            pystr::repr(&n)
                        ),
                        self.pos - (len + 1),
                    ));
                }
                self.names.push((n, gid));
            }
            Some(gid)
        } else {
            None
        };
        let sub_verbose = (verbose || add & F_X != 0) && del & F_X == 0;
        let inner = self.parse_alternation(depth + 1, false, sub_verbose)?;
        if !self.eat(')') {
            return Err(syntax("missing ), unterminated subpattern", start));
        }
        if let Some(gid) = index {
            let w = self.width(&inner, start)?;
            if let Some(slot) = self.widths.get_mut(gid) {
                *slot = Some(w);
            }
        }
        Ok(GroupOut::Node(if atomic {
            Node::Atomic(Box::new(inner))
        } else if add != 0 || del != 0 {
            Node::Scoped {
                add,
                del,
                node: Box::new(inner),
            }
        } else {
            Node::Group {
                index,
                node: Box::new(inner),
            }
        }))
    }

    fn parse_look(
        &mut self,
        ch: char,
        depth: usize,
        start: usize,
        verbose: bool,
    ) -> Result<Node, PyReError> {
        let mut behind = false;
        let mut kind = ch;
        let outer = self.lookbehind_groups;
        if ch == '<' {
            let Some(c) = self.token() else {
                return Err(syntax("unexpected end of pattern", self.pos));
            };
            if c != "=" && c != "!" {
                return Err(syntax(
                    format!("unknown extension ?<{c}"),
                    self.pos - (c.chars().count() + 2),
                ));
            }
            kind = c.chars().next().unwrap_or('=');
            behind = true;
            if outer.is_none() {
                self.lookbehind_groups = Some(self.groups + 1);
            }
        }
        let inner = self.parse_alternation(depth + 1, false, verbose)?;
        if behind && outer.is_none() {
            self.lookbehind_groups = None;
        }
        if !self.eat(')') {
            return Err(syntax("missing ), unterminated subpattern", start));
        }
        Ok(Node::Look {
            behind,
            negate: kind == '!',
            node: Box::new(inner),
        })
    }

    /// `(?(` already consumed: a conditional `(?(id)yes|no)`.
    fn parse_cond(&mut self, depth: usize, start: usize, verbose: bool) -> Result<Node, PyReError> {
        self.guard(depth + 1)?;
        let condname = self.get_until(')', "group name")?;
        let len = condname.chars().count();
        let numeric = condname.chars().all(|c| c.is_ascii_digit());
        let group: u128 = if numeric {
            let g = py_int(&condname)?;
            if g == 0 {
                return Err(syntax("bad group number", self.pos - (len + 1)));
            }
            if g >= MAXGROUPS {
                return Err(syntax(
                    format!("invalid group reference {g}"),
                    self.pos - (len + 1),
                ));
            }
            if !self.grouprefpos.iter().any(|&(k, _)| k == g) {
                self.grouprefpos.push((g, self.pos - len - 1));
            }
            g
        } else {
            self.check_group_name(&condname, 1)?;
            match self.names.iter().find(|(k, _)| *k == condname) {
                Some(&(_, gid)) => gid as u128,
                None => {
                    return Err(syntax(
                        format!("unknown group name {}", pystr::repr(&condname)),
                        self.pos - (len + 1),
                    ));
                }
            }
        };
        let gid = usize::try_from(group).unwrap_or(usize::MAX);
        self.check_lookbehind_group(gid)?;
        let yes = self.parse_branch(depth + 1, false, verbose)?;
        let no = if self.eat('|') {
            let no = self.parse_branch(depth + 1, false, verbose)?;
            if self.peek() == Some('|') {
                return Err(syntax(
                    "conditional backref with more than two branches",
                    self.pos,
                ));
            }
            Some(no)
        } else {
            None
        };
        if !self.eat(')') {
            return Err(syntax("missing ), unterminated subpattern", start));
        }
        if !self.is_closed(gid) {
            self.defer(unsupported(
                "a conditional on a group that is still open or defined later is not translated",
                start,
            ));
        }
        Ok(Node::Cond {
            group: gid,
            yes: Box::new(yes),
            no: no.map(Box::new),
        })
    }

    /// `_parse_flags`: `(?flags)` (`None`) or `(?flags:` / `(?-flags:` (`Some((add, del))`); the first flag
    /// letter, or `-`, is consumed.
    fn parse_flags(&mut self, first: char) -> Result<Option<(u32, u32)>, PyReError> {
        let (mut add, mut del) = (0u32, 0u32);
        let mut tok = String::from(first);
        let unknown = |p: &Self, tok: &str, otherwise: &str| {
            let alpha = {
                let mut it = tok.chars();
                matches!((it.next(), it.next()), (Some(c), None) if chars::isalpha_char(c))
            };
            syntax(
                if alpha { "unknown flag" } else { otherwise },
                p.pos - tok.chars().count(),
            )
        };
        if first != '-' {
            loop {
                let flag = token_flag(&tok).unwrap_or(0);
                if flag == F_L {
                    return Err(syntax(
                        "bad inline flags: cannot use 'L' flag with a str pattern",
                        self.pos,
                    ));
                }
                add |= flag;
                if flag & TYPE_FLAGS != 0 && add & TYPE_FLAGS != flag {
                    return Err(syntax(
                        "bad inline flags: flags 'a', 'u' and 'L' are incompatible",
                        self.pos,
                    ));
                }
                let Some(next) = self.token() else {
                    return Err(syntax("missing -, : or )", self.pos));
                };
                tok = next;
                if matches!(tok.as_str(), ")" | "-" | ":") {
                    break;
                }
                if token_flag(&tok).is_none() {
                    return Err(unknown(self, &tok, "missing -, : or )"));
                }
            }
        }
        if tok == ")" {
            self.flags |= add;
            return Ok(None);
        }
        if add & GLOBAL_FLAGS != 0 {
            return Err(syntax(
                "bad inline flags: cannot turn on global flag",
                self.pos - 1,
            ));
        }
        if tok == "-" {
            let Some(next) = self.token() else {
                return Err(syntax("missing flag", self.pos));
            };
            tok = next;
            if token_flag(&tok).is_none() {
                return Err(unknown(self, &tok, "missing flag"));
            }
            loop {
                let flag = token_flag(&tok).unwrap_or(0);
                if flag & TYPE_FLAGS != 0 {
                    return Err(syntax(
                        "bad inline flags: cannot turn off flags 'a', 'u' and 'L'",
                        self.pos,
                    ));
                }
                del |= flag;
                let Some(next) = self.token() else {
                    return Err(syntax("missing :", self.pos));
                };
                tok = next;
                if tok == ":" {
                    break;
                }
                if token_flag(&tok).is_none() {
                    return Err(unknown(self, &tok, "missing :"));
                }
            }
        }
        if del & GLOBAL_FLAGS != 0 {
            return Err(syntax(
                "bad inline flags: cannot turn off global flag",
                self.pos - 1,
            ));
        }
        if add & del != 0 {
            return Err(syntax(
                "bad inline flags: flag turned on and off",
                self.pos - 1,
            ));
        }
        Ok(Some((add, del)))
    }

    /// `getuntil`: text up to `terminator`, which is consumed.
    fn get_until(&mut self, terminator: char, what: &str) -> Result<String, PyReError> {
        let mut s = String::new();
        let mut len = 0usize;
        loop {
            let Some(tok) = self.token() else {
                if s.is_empty() {
                    return Err(syntax(format!("missing {what}"), self.pos));
                }
                return Err(syntax(
                    format!("missing {terminator}, unterminated name"),
                    self.pos - len,
                ));
            };
            let mut it = tok.chars();
            if it.next() == Some(terminator) && it.next().is_none() {
                if s.is_empty() {
                    return Err(syntax(format!("missing {what}"), self.pos - 1));
                }
                return Ok(s);
            }
            len += tok.chars().count();
            s.push_str(&tok);
        }
    }

    /// `checkgroupname(name, offset)`.
    fn check_group_name(&self, name: &str, offset: usize) -> Result<(), PyReError> {
        if pystr::is_identifier(name) {
            return Ok(());
        }
        Err(syntax(
            format!("bad character in group name {}", pystr::repr(name)),
            self.pos - (name.chars().count() + offset),
        ))
    }

    /// `state.checkgroup`: the group is closed.
    fn is_closed(&self, gid: usize) -> bool {
        matches!(self.widths.get(gid), Some(Some(_)))
    }

    /// A reference to `gid` must name a closed group, and not one inside the current lookbehind. The first
    /// error is reported `open_offset` characters back (`len(escape)`, `len(name) + 1`).
    fn check_group_ref(&self, gid: usize, open_offset: usize) -> Result<(), PyReError> {
        if !self.is_closed(gid) {
            return Err(syntax(
                "cannot refer to an open group",
                self.pos - open_offset,
            ));
        }
        self.check_lookbehind_group(gid)
    }

    /// `state.checklookbehindgroup`.
    fn check_lookbehind_group(&self, gid: usize) -> Result<(), PyReError> {
        if let Some(lb) = self.lookbehind_groups {
            if !self.is_closed(gid) {
                return Err(syntax("cannot refer to an open group", self.pos));
            }
            if gid >= lb {
                return Err(syntax(
                    "cannot refer to group defined in the same lookbehind subpattern",
                    self.pos,
                ));
            }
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
            'x' => Ok(Node::Lit(self.hex_escape(2, 'x', at)?)),
            'u' => Ok(Node::Lit(self.hex_escape(4, 'u', at)?)),
            'U' => {
                let cp = self.hex_escape(8, 'U', at)?;
                if cp > 0x10FFFF {
                    return Err(syntax(format!("bad escape \\U{cp:08x}"), at));
                }
                Ok(Node::Lit(cp))
            }
            'N' => {
                if !self.eat('{') {
                    return Err(syntax("missing {", self.pos));
                }
                let name = self.get_until('}', "character name")?;
                // Python looks the name up here, and goes on (a later error is then its error) or raises
                // `undefined character name`; without the name table, which it is is unknown: stop
                Err(unsupported(
                    format!("\\N{{{name}}} named escapes are not translated"),
                    at,
                ))
            }
            '0' => {
                let mut v = 0u32;
                for _ in 0..2 {
                    match self.peek().filter(|&d| is_octal(d)) {
                        Some(d) => {
                            v = v * 8 + d.to_digit(8).unwrap_or(0);
                            self.adv();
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
                        let mut digits = String::from(c);
                        for _ in 0..2 {
                            match self.peek().filter(|&d| is_octal(d)) {
                                Some(d) => {
                                    v = v * 8 + d.to_digit(8).unwrap_or(0);
                                    digits.push(d);
                                    self.adv();
                                }
                                None => break,
                            }
                        }
                        if v > 0o377 {
                            return Err(syntax(
                                format!("octal escape value \\{digits} outside of range 0-0o377"),
                                at,
                            ));
                        }
                        return Ok(Node::Lit(v));
                    }
                    return Err(syntax(format!("bad escape \\{c}"), at));
                }
                let mut digits = String::from(c);
                if let Some(d) = self.peek().filter(char::is_ascii_digit) {
                    digits.push(d);
                    self.adv();
                    if is_octal(c)
                        && is_octal(d)
                        && let Some(e) = self.peek().filter(|&e| is_octal(e))
                    {
                        digits.push(e);
                        self.adv();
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
                    self.check_group_ref(gid, digits.len() + 1)?;
                    return Ok(Node::Backref(gid));
                }
                Err(syntax(format!("invalid group reference {gid}"), at + 1))
            }
            c if c.is_ascii_alphabetic() => Err(syntax(format!("bad escape \\{c}"), at)),
            c => Ok(Node::Lit(u32::from(c))),
        }
    }

    /// Exactly `n` hex digits (after `\x`, `\u`, `\U`).
    fn hex_escape(&mut self, n: usize, letter: char, at: usize) -> Result<u32, PyReError> {
        let mut v: u64 = 0;
        let mut digits = String::new();
        for _ in 0..n {
            match self.peek().and_then(|d| d.to_digit(16).map(|v| (d, v))) {
                Some((c, d)) => {
                    v = v * 16 + u64::from(d);
                    digits.push(c);
                    self.adv();
                }
                None => {
                    return Err(syntax(format!("incomplete escape \\{letter}{digits}"), at));
                }
            }
        }
        // `int(digits, 16)` of 0x80000000 and more does not fit a C int: an OverflowError, not a bad escape
        if v > 0x7fff_ffff {
            return Err(PyReError::new(
                ErrorKind::Overflow,
                "Python int too large to convert to C int",
            ));
        }
        u32::try_from(v).map_err(|_| syntax(format!("bad escape \\{letter}{digits}"), at))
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
                // `bad character range %s-%s` with the two tokens (a character, or a backslash and the character
                // after it, even when the escape goes on: `\01` is `\0` here), at `tell() - (len(this) + 1 +
                // len(that))`, where `tell()` is after the whole second escape
                let bad_range = |p: &Self| {
                    let width = |c: char| if c == '\\' { 2 } else { 1 };
                    let (w1, w2) = (width(this), width(that));
                    let first: String = p.src[this_start..this_start + w1].iter().collect();
                    let second: String = p.src[that_start..that_start + w2].iter().collect();
                    syntax(
                        format!("bad character range {first}-{second}"),
                        p.pos.saturating_sub(w1 + 1 + w2),
                    )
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

    /// `getwidth`: the shortest and longest match, in code points (never more than `MAXWIDTH`).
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

/// The count of a `{m,n}`: `OverflowError` from 4294967295 on, as in Python.
fn parse_count(digits: &str) -> Result<u64, PyReError> {
    let v = py_int(digits)?;
    if v >= u128::from(MAXREPEAT) {
        return Err(PyReError::new(
            ErrorKind::Overflow,
            "the repetition number is too large",
        ));
    }
    Ok(u64::try_from(v).unwrap_or(MAXREPEAT))
}

/// Whether a node contains a capturing group that can match the empty string.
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
        Node::Repeat { node: inner, .. }
        | Node::Look { node: inner, .. }
        | Node::Scoped { node: inner, .. }
        | Node::Atomic(inner) => has_nullable_capture(inner, widths)?,
        Node::Cond { yes, no, .. } => {
            has_nullable_capture(yes, widths)?
                || match no {
                    Some(n) => has_nullable_capture(n, widths)?,
                    None => false,
                }
        }
        _ => false,
    })
}

/// The capturing groups a node always sets when it matches (`must`) and the ones it may set (`may`).
fn groups_set(node: &Node, must: &mut Vec<usize>, may: &mut Vec<usize>) {
    match node {
        Node::Group { index, node: inner } => {
            if let Some(i) = index {
                must.push(*i);
                may.push(*i);
            }
            groups_set(inner, must, may);
        }
        Node::Cat(v) => v.iter().for_each(|n| groups_set(n, must, may)),
        Node::Alt(v) => {
            let mut common: Option<Vec<usize>> = None;
            for n in v {
                let (mut m, mut y) = (Vec::new(), Vec::new());
                groups_set(n, &mut m, &mut y);
                may.extend(y);
                common = Some(match common {
                    None => m,
                    Some(c) => c.into_iter().filter(|g| m.contains(g)).collect(),
                });
            }
            must.extend(common.unwrap_or_default());
        }
        Node::Repeat {
            node: inner, min, ..
        } => {
            let mut m = Vec::new();
            groups_set(inner, &mut m, may);
            if *min >= 1 {
                must.extend(m);
            }
        }
        Node::Look {
            negate,
            node: inner,
            ..
        } => {
            let mut m = Vec::new();
            groups_set(inner, &mut m, may);
            if !negate {
                must.extend(m);
            }
        }
        Node::Scoped { node: inner, .. } | Node::Atomic(inner) => groups_set(inner, must, may),
        Node::Cond { yes, no, .. } => {
            let (mut my, mut mn) = (Vec::new(), Vec::new());
            groups_set(yes, &mut my, may);
            if let Some(n) = no {
                groups_set(n, &mut mn, may);
            }
            must.extend(my.into_iter().filter(|g| mn.contains(g)));
        }
        _ => {}
    }
}

/// Whether a node has a capturing group that a match can leave out.
fn has_skippable_capture(node: &Node) -> bool {
    let (mut must, mut may) = (Vec::new(), Vec::new());
    groups_set(node, &mut must, &mut may);
    may.iter().any(|g| !must.contains(g))
}

/// Whether the translation of a node needs the backtracking engine (it has a lookaround, an atomic group, a
/// backreference, a conditional, a possessive quantifier or an assertion made of lookarounds).
fn needs_backtracking(node: &Node) -> bool {
    match node {
        Node::Atomic(_)
        | Node::Look { .. }
        | Node::Backref(_)
        | Node::Cond { .. }
        | Node::End
        | Node::WordBoundary
        | Node::NotWordBoundary => true,
        Node::Repeat {
            node: inner,
            possessive,
            ..
        } => *possessive || needs_backtracking(inner),
        Node::Group { node: inner, .. } | Node::Scoped { node: inner, .. } => {
            needs_backtracking(inner)
        }
        Node::Cat(v) | Node::Alt(v) => v.iter().any(needs_backtracking),
        _ => false,
    }
}

/// A capturing group that can match the empty string inside a loop: Python records the empty last iteration
/// (`(a*)*` on `a` gives group 1 = ``), the Rust engines keep the last non-empty one. Refused, not guessed.
///
/// Also refused: a group that a pass of a loop may leave out, when the loop is possessive (Python does not undo
/// the marks of a failed pass there: `(?:(a)|b)*+c` on `abc` gives group 1 = (1, 1)) or when the backtracking
/// engine runs the loop (it forgets the group at a pass that leaves it out, Python keeps the earlier value).
fn check_empty_loops(node: &Node, widths: &[Option<Width>]) -> Result<(), PyReError> {
    match node {
        Node::Repeat {
            node: inner,
            max,
            possessive,
            ..
        } => {
            if max.is_none_or(|m| m > 1) && has_nullable_capture(inner, widths)? {
                return Err(unsupported(
                    "a capturing group that can match empty inside a loop is not translated",
                    0,
                ));
            }
            if has_skippable_capture(inner)
                && (*possessive || (max.is_none_or(|m| m > 1) && needs_backtracking(inner)))
            {
                return Err(unsupported(
                    "a capturing group that a pass of a possessive loop, or of a loop with lookarounds, may leave \
                     out is not translated",
                    0,
                ));
            }
            check_empty_loops(inner, widths)
        }
        Node::Group { node: inner, .. }
        | Node::Look { node: inner, .. }
        | Node::Scoped { node: inner, .. }
        | Node::Atomic(inner) => check_empty_loops(inner, widths),
        Node::Cat(v) | Node::Alt(v) => v.iter().try_for_each(|n| check_empty_loops(n, widths)),
        Node::Cond { yes, no, .. } => {
            check_empty_loops(yes, widths)?;
            match no {
                Some(n) => check_empty_loops(n, widths),
                None => Ok(()),
            }
        }
        _ => Ok(()),
    }
}

/// The checks `_compile` makes of a look-behind, in the order it reaches them (an outer one before the ones
/// inside it, then left to right).
fn check_lookbehinds(node: &Node, widths: &[Option<Width>]) -> Result<(), PyReError> {
    match node {
        Node::Look {
            behind,
            node: inner,
            ..
        } => {
            if *behind {
                let (lo, hi) = node_width(inner, widths, 0)?;
                if lo > MAXCODE {
                    return Err(PyReError::new(ErrorKind::Syntax, "looks too much behind"));
                }
                if lo != hi {
                    return Err(PyReError::new(
                        ErrorKind::Syntax,
                        "look-behind requires fixed-width pattern",
                    ));
                }
            }
            check_lookbehinds(inner, widths)
        }
        Node::Group { node: inner, .. }
        | Node::Scoped { node: inner, .. }
        | Node::Atomic(inner)
        | Node::Repeat { node: inner, .. } => check_lookbehinds(inner, widths),
        Node::Cat(v) | Node::Alt(v) => v.iter().try_for_each(|n| check_lookbehinds(n, widths)),
        Node::Cond { yes, no, .. } => {
            check_lookbehinds(yes, widths)?;
            match no {
                Some(n) => check_lookbehinds(n, widths),
                None => Ok(()),
            }
        }
        _ => Ok(()),
    }
}

/// Shortest and longest match of a node (`getwidth`).
pub fn node_width(node: &Node, groups: &[Option<Width>], at: usize) -> Result<Width, PyReError> {
    let cap = MAXWIDTH;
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
            let (mut lo, mut hi) = (0u128, 0u128);
            for n in v {
                let (a, b) = node_width(n, groups, at)?;
                lo = lo.saturating_add(a).min(cap);
                hi = hi.saturating_add(b).min(cap);
            }
            (lo, hi)
        }
        Node::Alt(v) => {
            let (mut lo, mut hi) = (cap, 0u128);
            for n in v {
                let (a, b) = node_width(n, groups, at)?;
                lo = lo.min(a);
                hi = hi.max(b);
            }
            (lo, hi)
        }
        Node::Group { node, .. } | Node::Scoped { node, .. } | Node::Atomic(node) => {
            node_width(node, groups, at)?
        }
        Node::Repeat { node, min, max, .. } => {
            let (a, b) = node_width(node, groups, at)?;
            let lo = a.saturating_mul(u128::from(*min)).min(cap);
            let hi = match max {
                Some(m) => b.saturating_mul(u128::from(*m)).min(cap),
                None if b == 0 => 0,
                None => cap,
            };
            (lo, hi)
        }
        Node::Backref(g) => match groups.get(*g) {
            Some(Some(w)) => *w,
            _ => return Err(syntax("cannot refer to an open group", at)),
        },
        Node::Cond { yes, no, .. } => {
            let (i, j) = node_width(yes, groups, at)?;
            match no {
                Some(n) => {
                    let (l, h) = node_width(n, groups, at)?;
                    (i.min(l), j.max(h))
                }
                None => (0, j),
            }
        }
    })
}
