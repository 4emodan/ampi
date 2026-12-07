//! Writes a parsed Python pattern as the syntax of the `regex` or `fancy-regex` crate.
//!
//! Every Python class (`\w \s \d` and their negations, inside sets too, `.`, `\b`, `$`) becomes an explicit
//! construct built from the generated tables (or, under `re.A`, from the ASCII classes), never a Unicode class
//! of the Rust crates. `re.I` is not passed on as `(?i)`: a literal or set becomes the class of all characters
//! Python's matcher accepts for it (see [`crate::case`]). The flags that Python applies to a part of the pattern
//! (`(?i:...)`) are followed while writing, so the text never carries an inline flag.

use std::sync::OnceLock;

use super::class::{CharClass, MAX_CP};
use super::error::{ErrorKind, PyReError};
use super::flags::Flags;
use super::parse::{Category, ClassItem, F_A, F_I, F_M, F_S, F_U, MAXREPEAT, Node};
use crate::case;
use crate::tables;

/// Which wrapper the text goes into.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// `search`, `match` (with a `\A` in front), `sub`, `finditer`.
    Search,
    /// `fullmatch`: the text is wrapped as `\A(?:...)\z`, so a `$` in the last position is just the end.
    Full,
}

/// The translated pattern and whether only `fancy-regex` can run it.
#[derive(Debug, Clone)]
pub struct Emitted {
    /// Pattern text.
    pub src: String,
    /// Uses lookaround, a backreference, `\b`/`\B`, a conditional, an atomic group or Python's `$`.
    pub fancy: bool,
}

/// The flags that change what a node matches, as they are at that node.
#[derive(Debug, Clone, Copy)]
struct Lex {
    ignore_case: bool,
    multiline: bool,
    dotall: bool,
    ascii: bool,
}

impl Lex {
    fn of(flags: Flags) -> Lex {
        Lex {
            ignore_case: flags.contains(Flags::I),
            multiline: flags.contains(Flags::M),
            dotall: flags.contains(Flags::S),
            ascii: flags.contains(Flags::A),
        }
    }

    /// `_combine_flags`: a type flag (`a`, `u`) turned on replaces the one in force.
    fn scoped(self, add: u32, del: u32) -> Lex {
        let on = |old: bool, bit: u32| (old || add & bit != 0) && del & bit == 0;
        Lex {
            ignore_case: on(self.ignore_case, F_I),
            multiline: on(self.multiline, F_M),
            dotall: on(self.dotall, F_S),
            ascii: if add & (F_A | F_U) != 0 {
                add & F_A != 0
            } else {
                self.ascii
            },
        }
    }
}

struct Emitter {
    lex: Lex,
    mode: Mode,
    fancy: bool,
    word_text: [Option<String>; 2],
    /// Writing the pattern for [`superset`]: assertions are left out, atomic groups are plain groups.
    superset: bool,
}

/// Translates `node` under `flags`.
///
/// # Errors
/// `ErrorKind::Unsupported` for a backreference under `re.I` (Python compares lower-cased characters there).
pub fn emit(node: &Node, flags: Flags, mode: Mode) -> Result<Emitted, PyReError> {
    let mut e = Emitter {
        lex: Lex::of(flags),
        mode,
        fancy: false,
        word_text: [None, None],
        superset: false,
    };
    let mut out = String::new();
    e.node(node, true, &mut out)?;
    Ok(Emitted {
        src: out,
        fancy: e.fancy,
    })
}

/// The most characters a check of a match needs before the place the match starts (the longest lookbehind), or
/// `None` when `node` has a backreference or a conditional, which cannot be loosened.
fn context_chars(node: &Node) -> Option<usize> {
    fn width(node: &Node) -> Option<usize> {
        Some(match node {
            Node::Lit(_) | Node::Any | Node::Set { .. } => 1,
            Node::Cat(v) => v.iter().try_fold(0usize, |a, n| Some(a + width(n)?))?,
            Node::Alt(v) => v.iter().try_fold(0usize, |a, n| Some(a.max(width(n)?)))?,
            Node::Group { node, .. } | Node::Scoped { node, .. } | Node::Atomic(node) => {
                width(node)?
            }
            Node::Repeat { node, max, .. } => {
                width(node)?.checked_mul(usize::try_from((*max)?).ok()?)?
            }
            Node::Backref(_) | Node::Cond { .. } => return None,
            _ => 0,
        })
    }
    match node {
        Node::Backref(_) | Node::Cond { .. } => None,
        Node::Look { behind, node, .. } => {
            let inner = context_chars(node)?;
            // a lookbehind starts `width` characters back and, there, checks what an `\A`, `^` or `\b` of its own
            // (at least one character) or a lookbehind inside it looks at
            Some(if *behind {
                width(node)? + inner.max(1)
            } else {
                inner
            })
        }
        Node::Group { node, .. }
        | Node::Scoped { node, .. }
        | Node::Atomic(node)
        | Node::Repeat { node, .. } => context_chars(node),
        Node::Cat(v) | Node::Alt(v) => v
            .iter()
            .try_fold(0usize, |a, n| Some(a.max(context_chars(n)?))),
        _ => Some(0),
    }
}

/// A pattern for the `regex` crate that matches at every place where a match of `node` can start, and perhaps at
/// more: lookarounds, `\b`, `\B` and Python's `$` are left out and atomic groups and possessive quantifiers are
/// plain. With the number of characters of context a check of a match needs before its start (the longest
/// lookbehind, at least one for `^`, `\A` and `\b`; at most 16). `None` when the pattern has a backreference or a
/// conditional, or looks too far behind.
#[must_use]
pub fn superset(node: &Node, flags: Flags) -> Option<(String, usize)> {
    let ctx = context_chars(node)?.max(1);
    if ctx > 16 {
        return None;
    }
    let mut e = Emitter {
        lex: Lex::of(flags),
        mode: Mode::Search,
        fancy: false,
        word_text: [None, None],
        superset: true,
    };
    let mut out = String::new();
    e.node(node, false, &mut out).ok()?;
    Some((out, ctx))
}

/// The condition `search` of Python puts on the first character of a match that the pattern's own text does not
/// show: when the pattern starts with a set, possibly inside groups, the compiler copies the set into the
/// pattern's info block as a quick test, and compiles that copy under the flags of the whole pattern, not of the
/// group it came from. So under `re.A` a `(?u:\w)` at the start finds nothing but ASCII letters when searching
/// (`match` and `fullmatch` do not use the test). Returns the lookahead that applies it, or `None` when it
/// cannot differ from the pattern itself.
#[must_use]
pub fn search_guard(node: &Node, flags: Flags) -> Option<String> {
    let global = Lex::of(flags);
    let mut lex = global;
    let mut cur = node;
    loop {
        match cur {
            Node::Cat(v) => cur = v.first()?,
            Node::Group { node, .. } => cur = node,
            Node::Scoped { add, del, node } => {
                lex = lex.scoped(*add, *del);
                cur = node;
            }
            _ => break,
        }
    }
    let Node::Set { negate, items } = cur else {
        return None;
    };
    // Only a category depends on the flags (`\w`, `\W`, `\d`, ...), and only when the group's flags and the whole
    // pattern's differ in ASCII or Unicode: otherwise the copy is the set itself.
    if lex.ascii == global.ascii || !items.iter().any(|it| matches!(it, ClassItem::Cat(_))) {
        return None;
    }
    if lex.ignore_case {
        // `_get_charset_prefix` gives up on a set with a cased literal or range (cased under the group's flags)
        let cased = items.iter().any(|it| match *it {
            ClassItem::Lit(cp) => is_cased(cp, lex.ascii),
            ClassItem::Range(a, b) => b > BMP_END || range_has_cased(a, b, lex.ascii),
            ClassItem::Cat(_) => false,
        });
        if cased {
            return None;
        }
    }
    Some(format!(
        "(?={})",
        class_text(&set_class(*negate, items, false, global.ascii))
    ))
}

/// The largest [`weight`] of a pattern that is translated. About 30 microseconds of compile time per unit in an
/// unoptimized build (a few microseconds with optimizations) and three compilations per pattern, so the worst
/// accepted pattern takes seconds, never minutes. `\w{200}` (749 ranges a copy) is accepted, `\w{201}` is not.
pub const MAX_WEIGHT: u64 = 150_000;

/// A rough measure of how large the compiled automaton will be: the ranges of every class, multiplied out through
/// the repeats. The Rust engines expand `x{n}` into `n` copies, and a Unicode class of hundreds of ranges is a
/// large automaton by itself, so a repeat of `\w` is expensive to compile where Python's matcher just loops.
#[must_use]
pub fn weight(node: &Node, flags: Flags) -> u64 {
    weight_in(node, Lex::of(flags))
}

fn weight_in(node: &Node, lex: Lex) -> u64 {
    let word = if lex.ascii {
        4
    } else {
        u64::try_from(tables::RE_W.len()).unwrap_or(u64::MAX)
    };
    match node {
        Node::Empty
        | Node::Begin
        | Node::End
        | Node::BeginString
        | Node::EndString
        | Node::Backref(_) => 1,
        Node::Lit(_) => {
            if lex.ignore_case {
                4
            } else {
                1
            }
        }
        Node::Any => 2,
        Node::Set { negate, items } => {
            let class = set_class(*negate, items, lex.ignore_case, lex.ascii).without_surrogates();
            u64::try_from(class.ranges().len())
                .unwrap_or(u64::MAX)
                .max(1)
        }
        Node::Cat(v) | Node::Alt(v) => v
            .iter()
            .fold(0u64, |acc, n| acc.saturating_add(weight_in(n, lex))),
        Node::Group { node, .. } | Node::Atomic(node) => weight_in(node, lex),
        Node::Scoped { add, del, node } => weight_in(node, lex.scoped(*add, *del)),
        Node::Cond { yes, no, .. } => weight_in(yes, lex)
            .saturating_add(no.as_ref().map_or(0, |n| weight_in(n, lex)))
            .saturating_add(1),
        Node::Look { node, .. } => weight_in(node, lex).saturating_add(1),
        Node::WordBoundary | Node::NotWordBoundary => word.saturating_mul(2),
        Node::Repeat { node, min, max, .. } => {
            let copies = max.unwrap_or_else(|| min.saturating_add(1)).max(1);
            weight_in(node, lex).saturating_mul(copies)
        }
    }
}

fn never() -> &'static str {
    "[^\\x{0}-\\x{10FFFF}]"
}

fn push_literal(out: &mut String, cp: u32) {
    match char::from_u32(cp) {
        None => out.push_str(never()),
        Some(c) => {
            if "\\.+*?()|[]{}^$#&-~".contains(c) {
                out.push('\\');
            }
            out.push(c);
        }
    }
}

fn push_set_char(out: &mut String, cp: u32) {
    if let Some(c) = char::from_u32(cp) {
        if "\\[]^-&~|".contains(c) {
            out.push('\\');
        }
        out.push(c);
    }
}

/// A class as regex text (surrogates removed; empty is a class that matches nothing).
fn class_text(class: &CharClass) -> String {
    let class = class.without_surrogates();
    let mut out = String::new();
    match class.ranges() {
        [] => out.push_str(never()),
        [(a, b)] if a == b => push_literal(&mut out, *a),
        ranges => {
            out.push('[');
            for &(a, b) in ranges {
                push_set_char(&mut out, a);
                if b != a {
                    out.push('-');
                    push_set_char(&mut out, b);
                }
            }
            out.push(']');
        }
    }
    out
}

const ASCII_UPPER: (u32, u32) = (65, 90);

fn ascii_lower(cp: u32) -> u32 {
    if (ASCII_UPPER.0..=ASCII_UPPER.1).contains(&cp) {
        cp + 32
    } else {
        cp
    }
}

/// The classes of `\d \s \w` under `re.A`: ASCII only (`\s` is U+0009..U+000D and the space).
fn ascii_category(c: Category) -> CharClass {
    let digit = || CharClass::from_ranges([(48, 57)]);
    let space = || CharClass::from_ranges([(9, 13), (32, 32)]);
    let word = || CharClass::from_ranges([(48, 57), (65, 90), (95, 95), (97, 122)]);
    match c {
        Category::Digit => digit(),
        Category::NotDigit => digit().complement(),
        Category::Space => space(),
        Category::NotSpace => space().complement(),
        Category::Word => word(),
        Category::NotWord => word().complement(),
    }
}

fn category_class(c: Category, ascii: bool) -> CharClass {
    if ascii {
        return ascii_category(c);
    }
    match c {
        Category::Digit => CharClass::from_table(tables::RE_D),
        Category::NotDigit => CharClass::from_table(tables::RE_D).complement(),
        Category::Space => CharClass::from_table(tables::RE_S),
        Category::NotSpace => CharClass::from_table(tables::RE_S).complement(),
        Category::Word => CharClass::from_table(tables::RE_W),
        Category::NotWord => CharClass::from_table(tables::RE_W).complement(),
    }
}

fn changed_set() -> &'static CharClass {
    static SET: OnceLock<CharClass> = OnceLock::new();
    SET.get_or_init(|| CharClass::from_ranges(case::lowered_points().iter().map(|&(c, _)| (c, c))))
}

/// `{ch : lower(ch) in m}`: what `IN_UNI_IGNORE` (or `IN_IGNORE` under `re.A`) accepts for a set whose
/// lower-cased map is `m`.
fn lower_preimage(m: &CharClass, ascii: bool) -> CharClass {
    if ascii {
        let upper = CharClass::from_ranges([ASCII_UPPER]);
        let keep = m.subtract(&upper);
        let extra = (ASCII_UPPER.0..=ASCII_UPPER.1)
            .filter(|&c| m.contains(c + 32))
            .map(|c| (c, c));
        return CharClass::from_ranges(keep.ranges().iter().copied().chain(extra));
    }
    let keep = m.subtract(changed_set());
    let extra = case::lowered_points()
        .iter()
        .filter(|&&(_, lo)| m.contains(lo))
        .map(|&(c, _)| (c, c));
    CharClass::from_ranges(keep.ranges().iter().copied().chain(extra))
}

/// The lower-cased literal and (not under `re.A`) its `_EXTRA_CASES`.
fn literal_map(cp: u32, ascii: bool) -> CharClass {
    if ascii {
        let lo = ascii_lower(cp);
        return CharClass::from_ranges([(lo, lo)]);
    }
    let lo = case::simple_lower(cp);
    CharClass::from_ranges(
        std::iter::once((lo, lo)).chain(case::extra_cases(lo).iter().map(|&k| (k, k))),
    )
}

/// `_optimize_charset` for a range: lower-cased image of the range, plus (not under `re.A`) the extra cases of
/// its members.
fn range_map(a: u32, b: u32, ascii: bool) -> CharClass {
    let r = CharClass::from_ranges([(a, b)]);
    if ascii {
        let lo = a.max(ASCII_UPPER.0);
        let hi = b.min(ASCII_UPPER.1);
        let moved = if lo <= hi {
            vec![(lo + 32, hi + 32)]
        } else {
            Vec::new()
        };
        return CharClass::from_ranges(
            r.subtract(&CharClass::from_ranges([ASCII_UPPER]))
                .ranges()
                .iter()
                .copied()
                .chain(moved),
        );
    }
    let changed = case::lowered_points();
    let from = changed.partition_point(|&(c, _)| c < a);
    let inside: Vec<(u32, u32)> = changed
        .iter()
        .skip(from)
        .take_while(|&&(c, _)| c <= b)
        .copied()
        .collect();
    let moved = CharClass::from_ranges(inside.iter().map(|&(c, _)| (c, c)));
    let image = CharClass::from_ranges(
        r.subtract(&moved)
            .ranges()
            .iter()
            .copied()
            .chain(inside.iter().map(|&(_, lo)| (lo, lo))),
    );
    let extras: Vec<(u32, u32)> = case::EXTRA_CASES
        .iter()
        .filter(|&&(k, _)| image.contains(k))
        .flat_map(|&(_, vs)| vs.iter().map(|&v| (v, v)))
        .collect();
    image.union(&CharClass::from_ranges(extras))
}

/// `iscased` of the matcher: `re.A` knows only the ASCII letters.
fn is_cased(cp: u32, ascii: bool) -> bool {
    if ascii {
        (65..=90).contains(&cp) || (97..=122).contains(&cp)
    } else {
        case::iscased(cp)
    }
}

fn range_has_cased(a: u32, b: u32, ascii: bool) -> bool {
    if ascii {
        (a <= 90 && b >= 65) || (a <= 122 && b >= 97)
    } else {
        (a..=b.min(MAX_CP)).any(case::iscased)
    }
}

/// `RANGE_UNI_IGNORE`: the characters `L` (already lower-cased by the matcher) with `a <= L <= b` or
/// `a <= upper(L) <= b` (`_sre` `SRE(charset)`).
fn range_uni_ignore(a: u32, b: u32) -> CharClass {
    let uppered = case::uppered_points()
        .iter()
        .filter(|&&(_, up)| a <= up && up <= b)
        .map(|&(c, _)| (c, c));
    CharClass::from_ranges(std::iter::once((a, b)).chain(uppered))
}

/// Python's `_optimize_charset` keeps a character above U+FFFF out of the 64K bitmap: a literal stays as written
/// (so under `re.I` it matches the characters that lower-case to it, which for an upper-case literal is none) and
/// a range becomes `RANGE_UNI_IGNORE`. Either forces the case-insensitive treatment of the whole set.
const BMP_END: u32 = 0xFFFF;

fn set_class(negate: bool, items: &[ClassItem], ignore_case: bool, ascii: bool) -> CharClass {
    let hascased = ignore_case
        && items.iter().any(|it| match *it {
            ClassItem::Lit(cp) => cp > BMP_END || is_cased(cp, ascii),
            ClassItem::Range(a, b) => b > BMP_END || range_has_cased(a, b, ascii),
            ClassItem::Cat(_) => false,
        });
    let mut ranges: Vec<(u32, u32)> = Vec::new();
    for it in items {
        match *it {
            ClassItem::Lit(cp) => {
                if hascased && cp > BMP_END {
                    ranges.push((cp, cp));
                } else if hascased {
                    ranges.extend_from_slice(literal_map(cp, ascii).ranges());
                } else {
                    ranges.push((cp, cp));
                }
            }
            ClassItem::Range(a, b) => {
                if hascased {
                    if a <= BMP_END {
                        ranges.extend_from_slice(range_map(a, b.min(BMP_END), ascii).ranges());
                    }
                    if b > BMP_END {
                        ranges.extend_from_slice(range_uni_ignore(a, b).ranges());
                    }
                } else {
                    ranges.push((a, b));
                }
            }
            ClassItem::Cat(c) => ranges.extend_from_slice(category_class(c, ascii).ranges()),
        }
    }
    let mut class = CharClass::from_ranges(ranges);
    if hascased {
        class = lower_preimage(&class, ascii);
    }
    if negate { class.complement() } else { class }
}

impl Emitter {
    fn word(&mut self) -> String {
        let ascii = self.lex.ascii;
        self.word_text[usize::from(ascii)]
            .get_or_insert_with(|| class_text(&category_class(Category::Word, ascii)))
            .clone()
    }

    fn node(&mut self, node: &Node, tail: bool, out: &mut String) -> Result<(), PyReError> {
        match node {
            Node::Empty => {}
            Node::Lit(cp) => {
                if self.lex.ignore_case && is_cased(*cp, self.lex.ascii) {
                    let ascii = self.lex.ascii;
                    let class = lower_preimage(&literal_map(*cp, ascii), ascii);
                    out.push_str(&class_text(&class));
                } else {
                    push_literal(out, *cp);
                }
            }
            Node::Any => out.push_str(if self.lex.dotall { "(?s:.)" } else { "[^\\n]" }),
            Node::Set { negate, items } => out.push_str(&class_text(&set_class(
                *negate,
                items,
                self.lex.ignore_case,
                self.lex.ascii,
            ))),
            Node::Cat(v) => {
                let last = v.len().saturating_sub(1);
                for (i, n) in v.iter().enumerate() {
                    self.node(n, tail && i == last, out)?;
                }
            }
            Node::Alt(v) => {
                out.push_str("(?:");
                for (i, n) in v.iter().enumerate() {
                    if i > 0 {
                        out.push('|');
                    }
                    self.node(n, tail, out)?;
                }
                out.push(')');
            }
            Node::Group { index, node } => {
                out.push_str(if index.is_some() { "(" } else { "(?:" });
                self.node(node, tail, out)?;
                out.push(')');
            }
            Node::Scoped { add, del, node } => {
                let outer = self.lex;
                self.lex = outer.scoped(*add, *del);
                out.push_str("(?:");
                let r = self.node(node, tail, out);
                out.push(')');
                self.lex = outer;
                r?;
            }
            Node::Atomic(node) if self.superset => {
                out.push_str("(?:");
                self.node(node, tail, out)?;
                out.push(')');
            }
            Node::Atomic(node) => {
                self.fancy = true;
                out.push_str("(?>");
                self.node(node, tail, out)?;
                out.push(')');
            }
            Node::Repeat {
                node,
                min,
                max,
                lazy,
                possessive,
            } => {
                if self.superset && lookaround_only(node) {
                    return Ok(());
                }
                let mut atom = String::new();
                self.node(node, false, &mut atom)?;
                if lookaround_only(node) {
                    // fancy-regex refuses to repeat a lookaround. One that matches once matches again at the same
                    // place, so `x{n,m}` with n >= 1 is `x`, `x*`, `x?` and `x{0,m}` are "x or nothing" (the
                    // zero-width loop of Python takes `x` at most once), and `x{0}` never runs `x`.
                    if *max == Some(0) {
                        // only a capturing group inside has to stay, for the numbering
                        if has_capture(node) {
                            out.push_str(&format!("(?:(?!){atom}|)"));
                        }
                    } else if *min >= 1 {
                        out.push_str(&atom);
                    } else {
                        // zero width: possessive and greedy take the same way
                        out.push_str("(?:");
                        if *lazy {
                            out.push('|');
                            out.push_str(&atom);
                        } else {
                            out.push_str(&atom);
                            out.push('|');
                        }
                        out.push(')');
                    }
                    return Ok(());
                }
                let possessive = *possessive && !self.superset;
                let mut atomic_body = false;
                if possessive {
                    // CPython runs each pass of `x{m,n}+` as an atomic group too (`(?:a+){2}+` never matches
                    // `aa` there), so `x{m,n}+` is `(?>(?>x){m,n})`; a single character needs no inner group
                    self.fancy = true;
                    out.push_str("(?>");
                    if !matches!(**node, Node::Lit(_) | Node::Any | Node::Set { .. }) {
                        atom = format!("(?>{atom})");
                        atomic_body = true;
                    }
                }
                if atomic_body || is_atom(node) {
                    out.push_str(&atom);
                } else {
                    out.push_str("(?:");
                    out.push_str(&atom);
                    out.push(')');
                }
                push_quantifier(out, *min, *max);
                if *lazy {
                    out.push('?');
                }
                if possessive {
                    out.push(')');
                }
            }
            Node::End if self.superset && !self.lex.multiline => {}
            Node::WordBoundary | Node::NotWordBoundary | Node::Look { .. } if self.superset => {}
            Node::Begin => out.push_str(if self.lex.multiline { "(?m:^)" } else { "\\A" }),
            Node::End => {
                if self.lex.multiline {
                    out.push_str("(?m:$)");
                } else if tail && self.mode == Mode::Full {
                    out.push_str("\\z");
                } else {
                    // Python's `$`: the end, or before one final "\n"
                    self.fancy = true;
                    out.push_str("(?:\\z|(?=\\n\\z))");
                }
            }
            Node::BeginString => out.push_str("\\A"),
            Node::EndString => out.push_str("\\z"),
            Node::WordBoundary => {
                self.fancy = true;
                let w = self.word();
                out.push_str(&format!("(?:(?<={w})(?!{w})|(?<!{w})(?={w}))"));
            }
            Node::NotWordBoundary => {
                // Python 3.12 never matches `\B` on an empty string
                self.fancy = true;
                let w = self.word();
                out.push_str(&format!("(?:(?<={w})(?={w})|(?!\\A\\z)(?<!{w})(?!{w}))"));
            }
            Node::Look {
                behind,
                negate,
                node,
            } => {
                self.fancy = true;
                out.push_str("(?");
                if *behind {
                    out.push('<');
                }
                out.push(if *negate { '!' } else { '=' });
                self.node(node, false, out)?;
                out.push(')');
            }
            Node::Backref(n) => {
                if self.lex.ignore_case {
                    return Err(PyReError::new(
                        ErrorKind::Unsupported,
                        "a backreference under re.I compares lower-cased characters in Python; not translated",
                    ));
                }
                self.fancy = true;
                out.push_str(&format!("(?:\\{n})"));
            }
            Node::Cond { group, yes, no } => {
                let mut y = String::new();
                self.node(yes, false, &mut y)?;
                let mut n = String::new();
                if let Some(no) = no {
                    self.node(no, false, &mut n)?;
                }
                // both branches empty: matches the empty string whether the group took part or not
                if !(y.is_empty() && n.is_empty()) {
                    self.fancy = true;
                    out.push_str(&format!("(?({group})(?:{y})|(?:{n}))"));
                }
            }
        }
        Ok(())
    }
}

/// Whether `node` holds a capturing group.
fn has_capture(node: &Node) -> bool {
    match node {
        Node::Group { index, node } => index.is_some() || has_capture(node),
        Node::Look { node, .. }
        | Node::Scoped { node, .. }
        | Node::Atomic(node)
        | Node::Repeat { node, .. } => has_capture(node),
        Node::Cat(v) | Node::Alt(v) => v.iter().any(has_capture),
        Node::Cond { yes, no, .. } => has_capture(yes) || no.as_deref().is_some_and(has_capture),
        _ => false,
    }
}

/// Whether the text of `node` is a lookaround (or nothing) that fancy-regex will not repeat, however it is wrapped
/// in non-capturing groups.
fn lookaround_only(node: &Node) -> bool {
    match node {
        Node::Look { .. }
        | Node::Empty
        | Node::Begin
        | Node::End
        | Node::BeginString
        | Node::EndString => true,
        Node::Group { index: None, node } | Node::Scoped { node, .. } => lookaround_only(node),
        Node::Cat(v) => v.len() == 1 && v.iter().all(lookaround_only),
        // a repeat of a lookaround is the lookaround itself when it must run once
        Node::Repeat { node, min, max, .. } => {
            *min >= 1 && *max != Some(0) && lookaround_only(node)
        }
        _ => false,
    }
}

/// Whether the text of `node` can take a quantifier without a wrapping group.
fn is_atom(node: &Node) -> bool {
    matches!(
        node,
        Node::Lit(_)
            | Node::Any
            | Node::Set { .. }
            | Node::Group { .. }
            | Node::Scoped { .. }
            | Node::Atomic(_)
    )
}

fn push_quantifier(out: &mut String, min: u64, max: Option<u64>) {
    match (min, max) {
        (0, None) => out.push('*'),
        (1, None) => out.push('+'),
        (0, Some(1)) => out.push('?'),
        (n, None) => out.push_str(&format!("{{{n},}}")),
        (n, Some(m)) if n == m => out.push_str(&format!("{{{n}}}")),
        (n, Some(m)) => out.push_str(&format!("{{{n},{m}}}")),
    }
    debug_assert!(min < MAXREPEAT);
}
