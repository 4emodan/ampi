//! Writes a parsed Python pattern as the syntax of the `regex` or `fancy-regex` crate.
//!
//! Every Python class (`\w \s \d` and their negations, inside sets too, `.`, `\b`, `$`) becomes an explicit
//! construct built from the generated tables, never a Unicode class of the Rust crates. `re.I` is not passed on
//! as `(?i)`: a literal or set becomes the class of all characters Python's matcher accepts for it
//! (see [`crate::case`]).

use std::sync::OnceLock;

use super::class::{CharClass, MAX_CP};
use super::error::{ErrorKind, PyReError};
use super::flags::Flags;
use super::parse::{Category, ClassItem, MAXREPEAT, Node};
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
    /// Uses lookaround, a backreference, `\b`/`\B` or Python's `$`.
    pub fancy: bool,
}

struct Emitter {
    ignore_case: bool,
    multiline: bool,
    dotall: bool,
    mode: Mode,
    fancy: bool,
    word_text: Option<String>,
}

/// Translates `node` under `flags`.
///
/// # Errors
/// `ErrorKind::Unsupported` for a backreference under `re.I` (Python compares lower-cased characters there).
pub fn emit(node: &Node, flags: Flags, mode: Mode) -> Result<Emitted, PyReError> {
    let mut e = Emitter {
        ignore_case: flags.contains(Flags::I),
        multiline: flags.contains(Flags::M),
        dotall: flags.contains(Flags::S),
        mode,
        fancy: false,
        word_text: None,
    };
    let mut out = String::new();
    e.node(node, true, &mut out)?;
    Ok(Emitted {
        src: out,
        fancy: e.fancy,
    })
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
    let ignore_case = flags.contains(Flags::I);
    let word = u64::try_from(tables::RE_W.len()).unwrap_or(u64::MAX);
    match node {
        Node::Empty
        | Node::Begin
        | Node::End
        | Node::BeginString
        | Node::EndString
        | Node::Backref(_) => 1,
        Node::Lit(_) => {
            if ignore_case {
                4
            } else {
                1
            }
        }
        Node::Any => 2,
        Node::Set { negate, items } => {
            let class = set_class(*negate, items, ignore_case).without_surrogates();
            u64::try_from(class.ranges().len())
                .unwrap_or(u64::MAX)
                .max(1)
        }
        Node::Cat(v) | Node::Alt(v) => v
            .iter()
            .fold(0u64, |acc, n| acc.saturating_add(weight(n, flags))),
        Node::Group { node, .. } => weight(node, flags),
        Node::Look { node, .. } => weight(node, flags).saturating_add(1),
        Node::WordBoundary | Node::NotWordBoundary => word.saturating_mul(2),
        Node::Repeat { node, min, max, .. } => {
            let copies = max.unwrap_or_else(|| min.saturating_add(1)).max(1);
            weight(node, flags).saturating_mul(copies)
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

fn category_class(c: Category) -> CharClass {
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

/// `{ch : simple_lower(ch) in m}`: what `IN_UNI_IGNORE` accepts for a set whose lower-cased map is `m`.
fn lower_preimage(m: &CharClass) -> CharClass {
    let keep = m.subtract(changed_set());
    let extra = case::lowered_points()
        .iter()
        .filter(|&&(_, lo)| m.contains(lo))
        .map(|&(c, _)| (c, c));
    CharClass::from_ranges(keep.ranges().iter().copied().chain(extra))
}

/// The lower-cased literal and its `_EXTRA_CASES`.
fn literal_map(cp: u32) -> CharClass {
    let lo = case::simple_lower(cp);
    CharClass::from_ranges(
        std::iter::once((lo, lo)).chain(case::extra_cases(lo).iter().map(|&k| (k, k))),
    )
}

/// `_optimize_charset` for a range: lower-cased image of the range, plus the extra cases of its members.
fn range_map(a: u32, b: u32) -> CharClass {
    let r = CharClass::from_ranges([(a, b)]);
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

fn range_has_cased(a: u32, b: u32) -> bool {
    (a..=b.min(MAX_CP)).any(case::iscased)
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

fn set_class(negate: bool, items: &[ClassItem], ignore_case: bool) -> CharClass {
    let hascased = ignore_case
        && items.iter().any(|it| match *it {
            ClassItem::Lit(cp) => cp > BMP_END || case::iscased(cp),
            ClassItem::Range(a, b) => b > BMP_END || range_has_cased(a, b),
            ClassItem::Cat(_) => false,
        });
    let mut ranges: Vec<(u32, u32)> = Vec::new();
    for it in items {
        match *it {
            ClassItem::Lit(cp) => {
                if hascased && cp > BMP_END {
                    ranges.push((cp, cp));
                } else if hascased {
                    ranges.extend_from_slice(literal_map(cp).ranges());
                } else {
                    ranges.push((cp, cp));
                }
            }
            ClassItem::Range(a, b) => {
                if hascased {
                    if a <= BMP_END {
                        ranges.extend_from_slice(range_map(a, b.min(BMP_END)).ranges());
                    }
                    if b > BMP_END {
                        ranges.extend_from_slice(range_uni_ignore(a, b).ranges());
                    }
                } else {
                    ranges.push((a, b));
                }
            }
            ClassItem::Cat(c) => ranges.extend_from_slice(category_class(c).ranges()),
        }
    }
    let mut class = CharClass::from_ranges(ranges);
    if hascased {
        class = lower_preimage(&class);
    }
    if negate { class.complement() } else { class }
}

impl Emitter {
    fn word(&mut self) -> String {
        self.word_text
            .get_or_insert_with(|| class_text(&CharClass::from_table(tables::RE_W)))
            .clone()
    }

    fn node(&mut self, node: &Node, tail: bool, out: &mut String) -> Result<(), PyReError> {
        match node {
            Node::Empty => {}
            Node::Lit(cp) => {
                if self.ignore_case && case::iscased(*cp) {
                    let class = lower_preimage(&literal_map(*cp));
                    out.push_str(&class_text(&class));
                } else {
                    push_literal(out, *cp);
                }
            }
            Node::Any => out.push_str(if self.dotall { "(?s:.)" } else { "[^\\n]" }),
            Node::Set { negate, items } => {
                out.push_str(&class_text(&set_class(*negate, items, self.ignore_case)))
            }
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
            Node::Repeat {
                node,
                min,
                max,
                lazy,
            } => {
                let mut atom = String::new();
                self.node(node, false, &mut atom)?;
                if is_atom(node) {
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
            }
            Node::Begin => out.push_str(if self.multiline { "(?m:^)" } else { "\\A" }),
            Node::End => {
                if self.multiline {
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
                if self.ignore_case {
                    return Err(PyReError::new(
                        ErrorKind::Unsupported,
                        "a backreference under re.I compares lower-cased characters in Python; not translated",
                    ));
                }
                self.fancy = true;
                out.push_str(&format!("(?:\\{n})"));
            }
        }
        Ok(())
    }
}

/// Whether the text of `node` can take a quantifier without a wrapping group.
fn is_atom(node: &Node) -> bool {
    matches!(
        node,
        Node::Lit(_) | Node::Any | Node::Set { .. } | Node::Group { .. }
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
