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
mod ident_data;
mod parse;
mod pystr;

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, PoisonError};

pub use error::{ErrorKind, PyReError};
pub use flags::Flags;

use emit::{Emitted, Mode};

/// The backtracking limit given to `fancy-regex` (its default).
pub const DEFAULT_BACKTRACK_LIMIT: usize = 1_000_000;

/// Every difference from Python 3.12's `re` that is left, in one place: what Python accepts (or runs) and
/// [`PyRegex`] refuses, as `(name, what)`. Everything else that Python accepts compiles and matches the same, and
/// everything that Python refuses is refused with its exception type, message and position (`tests/regex_syntax.rs`
/// checks both against Python 3.12.3; `tests/regex_semantics.rs` checks that this list is exactly what is refused).
///
/// * `named-escape`: `\N{NAME}`, inside and outside a set. It needs the Unicode name table: 32,943 names that
///   are not algorithmic (875,487 bytes as text, about 440 KB packed with a word dictionary), the aliases and
///   the algorithmic names, with no crate to take them from. Refused as [`ErrorKind::Unsupported`], also where
///   Python says `undefined character name` (the table is what would tell).
/// * `template-flag`: `re.T` and `(?t)`, which only matter to a repeat (Python then raises), and `re.DEBUG`,
///   which prints the parsed pattern. Refused as [`ErrorKind::Unsupported`].
/// * `backreference-ignore-case`: a backreference (`\1`, `(?P=n)`) where `re.I` is in force compares
///   lower-cased characters in Python; the engines compare differently. [`ErrorKind::Unsupported`].
/// * `empty-capture-in-loop`: a capturing group that can match the empty string inside a loop (`(a*)*`):
///   Python records the empty last iteration, the engines keep the last non-empty one. [`ErrorKind::Unsupported`].
/// * `skipped-capture-in-loop`: a capturing group that a pass of a loop may leave out (`(?:(a)|b)`), when the
///   loop is possessive (`*+`; Python does not undo the marks of a failed pass, so `(?:(a)|b)*+c` on `abc` gives
///   group 1 = (1, 1)) or when the backtracking engine runs it (a loop with a lookaround, atomic group,
///   backreference, conditional, `\b` or `$` in it; the engine forgets the group at a pass that leaves it out,
///   Python keeps the value of the earlier pass). [`ErrorKind::Unsupported`].
/// * `conditional-open-group`: `(?(1)a|b)` where group 1 is still open or defined later in the pattern. Python
///   decides from its marks, which the engine does not keep that way. [`ErrorKind::Unsupported`].
/// * `large-repeat`: a class repeated so often that the engine automaton would be huge (`\w{1000000}`, which
///   Python runs as a loop): the weight limit of [`PyRegex::new`]. [`ErrorKind::Engine`].
/// * `limits`: more than 1000 capturing groups, or groups nested more than 150 deep. [`ErrorKind::Unsupported`].
/// * `empty-matches`: `finditer`, `sub` and `split` on a pattern that can match the empty string (the
///   rules of Python 3.7+ for an empty match next to a non-empty one). [`ErrorKind::EmptyMatch`].
/// * `split-groups`: `split` on a pattern with capturing groups (Python also returns the groups).
///   [`ErrorKind::Unsupported`].
/// * `backtrack-limit`: a search that exceeds the backtracking budget of `fancy-regex`, where Python runs on
///   (perhaps for a very long time). [`ErrorKind::BacktrackLimit`].
pub const KNOWN_DIFFERENCES: &[(&str, &str)] = &[
    (
        "named-escape",
        r"\N{NAME} (needs the Unicode name table, about 440 KB packed)",
    ),
    ("template-flag", "re.T, (?t) and re.DEBUG"),
    (
        "backreference-ignore-case",
        r"a backreference under re.I (\1, (?P=n))",
    ),
    (
        "empty-capture-in-loop",
        "a capturing group that can match empty inside a loop, like (a*)*",
    ),
    (
        "skipped-capture-in-loop",
        "a group a pass of a possessive loop, or of a loop with lookarounds, may leave out, like (?:(a)|b)*+",
    ),
    (
        "conditional-open-group",
        "(?(1)a|b) on a group that is still open or defined later",
    ),
    (
        "large-repeat",
        r"a class repeated so often that the automaton is huge, like \w{1000000}",
    ),
    (
        "limits",
        "more than 1000 groups, or nested more than 150 deep",
    ),
    (
        "empty-matches",
        "finditer, sub and split on a pattern that can match the empty string",
    ),
    ("split-groups", "split on a pattern with capturing groups"),
    (
        "backtrack-limit",
        "a search that exceeds the fancy-regex backtracking budget",
    ),
];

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

/// Backtracks `fancy-regex` may spend per call for each byte of text (rounded up to a power of two, at least
/// [`MIN_BUDGET_TEXT`]), on top of the base limit.
///
/// `fancy-regex` counts backtracks over a whole `search` call, across every start position, so a fixed limit
/// makes `a$` over a megabyte of text fail where Python (which has no limit) returns `None`. A search that has
/// to try every start position spends a few backtracks per byte, so the budget grows with the text; a pattern
/// that backtracks catastrophically still spends more than any such budget and fails with
/// [`ErrorKind::BacktrackLimit`] after at most about `base + 128 * text length` steps. A `search` that uses the
/// shortcut of [`Prefilter`] spends that again on its checks (each has [`CHECK_BACKTRACKS`], at most
/// `256 + len / 32` of them, and one that runs out only hands the search to the plain engine), so about twice.
const BACKTRACKS_PER_BYTE: usize = 128;
/// Texts shorter than this share one compiled engine (the budget is computed for this length).
const MIN_BUDGET_TEXT: usize = 4096;

fn budget(base: usize, text_len: usize) -> usize {
    let bucket = text_len.next_power_of_two().max(MIN_BUDGET_TEXT);
    base.saturating_add(bucket.saturating_mul(BACKTRACKS_PER_BYTE))
}

type Built = Result<Engine, PyReError>;

/// How `search` finds a match with a pattern that needs `fancy-regex` (lookaround, `\b`, `\B`, `$`): the VM of
/// `fancy-regex` tries every start position one by one, about 0.7 microseconds a byte for `\b(?:HTTP|status)...`,
/// where the `regex` crate scans a megabyte in a few milliseconds. So the places where a match can start are found
/// with `plain`, the pattern without its assertions (a superset: wherever the real pattern matches, it matches),
/// and each place is checked with `fancy-regex` on a text that starts `context` characters before it (what a
/// lookbehind or `\b` looks at), the pattern anchored there. The result is the one of a search over every
/// position: the first start where the real pattern matches, the same alternative of it.
struct Prefilter {
    plain: regex::Regex,
    /// The characters before a start that a check looks at (at least 1).
    context: usize,
    /// The translated pattern, with the first-character test.
    src: String,
    /// Anchored checks, one per number of context characters that the text had before the start.
    checks: Mutex<Vec<(usize, Arc<Built>)>>,
    /// Checks made and searches that gave up the shortcut, over the life of the pattern (for tests).
    checks_made: AtomicUsize,
    fallbacks: AtomicUsize,
}

impl Prefilter {
    fn new(plain_src: &str, context: usize, src: &str) -> Option<Self> {
        let plain = regex::RegexBuilder::new(plain_src)
            .size_limit(64 << 20)
            .build()
            .ok()?;
        Some(Self {
            plain,
            context,
            src: src.to_owned(),
            checks: Mutex::new(Vec::new()),
            checks_made: AtomicUsize::new(0),
            fallbacks: AtomicUsize::new(0),
        })
    }

    fn check(&self, before: usize) -> Arc<Built> {
        let mut checks = self.checks.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some((_, b)) = checks.iter().find(|(n, _)| *n == before) {
            return Arc::clone(b);
        }
        let src = if before == 0 {
            format!("\\A(?:{})", self.src)
        } else {
            format!("\\A(?s:.){{{before}}}(?:{})", self.src)
        };
        let b = Arc::new(Engine::build(&src, true, CHECK_BACKTRACKS));
        checks.push((before, Arc::clone(&b)));
        b
    }
}

/// The checks a search may make before it gives up on the shortcut and runs the whole text through
/// `fancy-regex`, as it would without it: a pattern whose candidates mostly fail the check (`\bx` on `xxxx...`)
/// is no faster that way, and this keeps it from being slower. This is `256 + len / 32`.
const MAX_CHECKS_BASE: usize = 256;
/// Backtracks one check may spend. A check that spends more (and fails with [`ErrorKind::BacktrackLimit`]) is not
/// an error of the search: the search carries on with the whole text through `fancy-regex`, with its own budget.
/// So the checks of a search spend at most `(256 + len / 32) * 4096`, which is `budget` less its base, and the
/// whole search at most about twice what it would without the shortcut.
const CHECK_BACKTRACKS: usize = 4096;
/// The bytes the `regex` crate may scan, per byte of text, over all the candidates of one search.
const MAX_SCAN_PER_BYTE: usize = 16;

/// One translated form of the pattern, compiled on first use. A `fancy-regex` engine has its backtrack limit
/// fixed at build time, so one engine is kept per budget (one per power of two of the text length).
struct Variant {
    emitted: Emitted,
    prefix: &'static str,
    suffix: &'static str,
    built: Mutex<Vec<(usize, Arc<Built>)>>,
    pre: Option<Prefilter>,
}

impl Variant {
    fn new(emitted: Emitted, prefix: &'static str, suffix: &'static str) -> Self {
        Self {
            emitted,
            prefix,
            suffix,
            built: Mutex::new(Vec::new()),
            pre: None,
        }
    }

    fn engine(&self, base: usize, text_len: usize) -> Result<Arc<Built>, PyReError> {
        // the plain engine has no limit, so one build serves every text
        let limit = if self.emitted.fancy {
            budget(base, text_len)
        } else {
            0
        };
        let mut built = self.built.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some((_, b)) = built.iter().find(|(l, _)| *l == limit) {
            return Ok(Arc::clone(b));
        }
        let src = format!("{}{}{}", self.prefix, self.emitted.src, self.suffix);
        let b = Arc::new(Engine::build(&src, self.emitted.fancy, limit));
        built.push((limit, Arc::clone(&b)));
        Ok(b)
    }

    /// The engine for a text of this length, or the compile error.
    fn ready(&self, base: usize, text_len: usize) -> Result<Arc<Built>, PyReError> {
        let b = self.engine(base, text_len)?;
        if let Err(e) = &*b {
            return Err(e.clone());
        }
        Ok(b)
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
    ///
    /// # Limits
    /// The Rust engines expand a repeat `x{n}` into `n` copies, so a pattern such as `\w{1000}` or
    /// `(?:\w{100}){100}`, which Python runs as a loop, is refused with [`ErrorKind::Engine`] instead of taking
    /// minutes to compile: the ranges of every class, multiplied out through the repeats, may weigh at most
    /// 150,000 (`\w{200}` passes, `\w{201}` does not; `a{65535}` and `[a-z]{65535}` do; `[a-z]{65535}` with `re.I`
    /// does not). All three forms of the pattern (search, anchored, whole) are compiled here, so a pattern that
    /// passes never fails later in `search`, `match_` or `fullmatch`; a compile takes a few seconds at worst.
    pub fn new(pattern: &str, flags: Flags) -> Result<Self, PyReError> {
        Self::with_backtrack_limit(pattern, flags, DEFAULT_BACKTRACK_LIMIT)
    }

    /// As [`PyRegex::new`] with the flags as Python's integer (`re.I | re.S` is 18).
    ///
    /// # Errors
    /// As [`PyRegex::new`]; `re.L` and `re.A | re.U` are [`ErrorKind::Value`] (Python's `ValueError`), `re.T`
    /// and `re.DEBUG` are [`ErrorKind::Unsupported`]; bits that are no flag are ignored, as Python does.
    pub fn from_flag_bits(pattern: &str, bits: u32) -> Result<Self, PyReError> {
        Self::new(pattern, Flags::from_bits(bits))
    }

    /// As [`PyRegex::new`], with the base step limit `fancy-regex` gets (a runaway pattern then fails with
    /// [`ErrorKind::BacktrackLimit`] instead of hanging). The limit given is a base: each call also gets 128
    /// steps per byte of text (rounded up to a power of two, at least 4,096 bytes), because `fancy-regex` counts
    /// the steps of all start positions of one call together and a plain search of a megabyte must not fail. A
    /// `search` that first looks for candidate starts with the `regex` crate also spends up to that much on
    /// checking them, so a runaway pattern fails after at most about twice the limit.
    ///
    /// # Errors
    /// As [`PyRegex::new`].
    pub fn with_backtrack_limit(
        pattern: &str,
        flags: Flags,
        limit: usize,
    ) -> Result<Self, PyReError> {
        let parsed = parse::parse(pattern, flags.bits())?;
        let flags = Flags::from_bits(parsed.flags);
        let min_width = parsed.min_width;
        let weight = emit::weight(&parsed.node, flags);
        if weight > emit::MAX_WEIGHT {
            return Err(PyReError::new(
                ErrorKind::Engine,
                format!(
                    "pattern too large to translate: its classes multiplied out through the repeats \
                     weigh {weight} (limit {})",
                    emit::MAX_WEIGHT
                ),
            ));
        }
        let search_form = emit::emit(&parsed.node, flags, Mode::Search)?;
        let full_form = emit::emit(&parsed.node, flags, Mode::Full)?;
        // only `search` (and what runs on it) takes the first-character test of Python's info block
        let searched = match emit::search_guard(&parsed.node, flags) {
            Some(guard) => emit::Emitted {
                src: format!("{guard}{}", search_form.src),
                fancy: true,
            },
            None => search_form.clone(),
        };
        let mut search_variant = Variant::new(searched, "", "");
        if search_variant.emitted.fancy
            && let Some((plain, context)) = emit::superset(&parsed.node, flags)
        {
            search_variant.pre = Prefilter::new(&plain, context, &search_variant.emitted.src);
        }
        let me = Self {
            pattern: pattern.to_owned(),
            flags,
            groups: parsed.groups,
            names: parsed.names,
            min_width,
            limit,
            anchored: Variant::new(search_form.clone(), "\\A(?:", ")"),
            search: search_variant,
            full: Variant::new(full_form, "\\A(?:", ")\\z"),
        };
        // surface an engine refusal now, for every form
        for v in [&me.search, &me.anchored, &me.full] {
            v.ready(limit, 0)?;
        }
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

    /// `(checks, give-ups)` of the search shortcut so far: how many candidate starts `fancy-regex` checked
    /// and how many searches ran out of the shortcut's limits and went on without it; `None` for a pattern that
    /// does not use the shortcut. A diagnostic, for tests of the work done.
    #[doc(hidden)]
    #[must_use]
    pub fn search_shortcut_stats(&self) -> Option<(usize, usize)> {
        self.search.pre.as_ref().map(|p| {
            (
                p.checks_made.load(Ordering::Relaxed),
                p.fallbacks.load(Ordering::Relaxed),
            )
        })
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
        let spans = match &v.pre {
            Some(pre) => self.run_prefiltered(v, pre, text, pos)?,
            None => self.run_engine(v, text, pos)?,
        };
        Ok(spans.map(|spans| PyMatch {
            text,
            spans,
            anchor: (0, 0),
            whole: None,
        }))
    }

    fn run_engine(&self, v: &Variant, text: &str, pos: usize) -> Result<Option<Spans>, PyReError> {
        let built = v.ready(self.limit, text.len())?;
        let Ok(engine) = &*built else {
            return Err(PyReError::new(ErrorKind::Engine, "engine not built"));
        };
        engine.captures_at(text, pos)
    }

    /// `search` from `pos` through the candidates of [`Prefilter`].
    fn run_prefiltered(
        &self,
        v: &Variant,
        pre: &Prefilter,
        text: &str,
        pos: usize,
    ) -> Result<Option<Spans>, PyReError> {
        let max_checks = MAX_CHECKS_BASE + text.len() / 32;
        let max_scan = MAX_SCAN_PER_BYTE * text.len() + 65_536;
        let (mut checks, mut scanned) = (0usize, 0usize);
        let mut from = pos;
        while from <= text.len() {
            let Some(m) = pre.plain.find_at(text, from) else {
                return Ok(None);
            };
            let start = m.start();
            scanned += m.end() - from;
            // the context before the start: up to `context` characters, as far back as there are some
            let mut ctx_start = start;
            let mut before = 0;
            for (i, _) in text[..start].char_indices().rev().take(pre.context) {
                ctx_start = i;
                before += 1;
            }
            let built = pre.check(before);
            let verdict = match &*built {
                Ok(engine) => engine.captures_at(&text[ctx_start..], 0),
                Err(e) => Err(e.clone()),
            };
            pre.checks_made.fetch_add(1, Ordering::Relaxed);
            match verdict {
                Ok(Some(mut spans)) => {
                    for span in spans.iter_mut().flatten() {
                        *span = (span.0 + ctx_start, span.1 + ctx_start);
                    }
                    if let Some(whole) = spans.first_mut() {
                        let end = whole.map_or(start, |w| w.1);
                        *whole = Some((start, end));
                    }
                    return Ok(Some(spans));
                }
                Ok(None) => {}
                // the check ran out of its small budget, or its engine could not be built: not an error of
                // the search, which carries on without the shortcut
                Err(_) => {
                    pre.fallbacks.fetch_add(1, Ordering::Relaxed);
                    return self.run_engine(v, text, start);
                }
            }
            checks += 1;
            if checks > max_checks || scanned > max_scan {
                // the shortcut is not paying: carry on from here as the engine would have
                pre.fallbacks.fetch_add(1, Ordering::Relaxed);
                return self.run_engine(v, text, start);
            }
            from = start + text[start..].chars().next().map_or(1, char::len_utf8);
        }
        Ok(None)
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
        // (byte offset, code point index) of the end of the previous match
        let mut anchor = (0, 0);
        while pos <= text.len() {
            let Some(mut m) = self.run(&self.search, text, pos)? else {
                break;
            };
            anchor = m.locate(anchor);
            pos = anchor.0;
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
    /// A known `(byte offset, code point index)` pair at or before the match: code point indices are counted
    /// from here, so `finditer` (which carries it forward from match to match) costs linear time in the text.
    anchor: (usize, usize),
    /// The code point span of the whole match, once known.
    whole: Option<(usize, usize)>,
}

impl<'t> PyMatch<'t> {
    fn char_index(&self, byte: usize) -> usize {
        let (from_byte, from_char) = self.anchor;
        if byte >= from_byte
            && let Some(s) = self.text.get(from_byte..byte)
        {
            return from_char + s.chars().count();
        }
        self.text.get(..byte).map_or(0, |s| s.chars().count())
    }

    /// Computes the code point span of the whole match from `anchor` (a byte offset and its code point index at
    /// or before the match) and returns the pair for the end of the match, the anchor of the next match.
    fn locate(&mut self, anchor: (usize, usize)) -> (usize, usize) {
        self.anchor = anchor;
        let (sb, eb) = self.byte_span();
        let start = self.char_index(sb);
        self.anchor = (sb, start);
        let end = self.char_index(eb);
        self.whole = Some((start, end));
        // group spans lie inside the match, so they count from its start (one before it, in a lookbehind,
        // count from the start of the text)
        (eb, end)
    }

    /// `m.start()`, in code points.
    #[must_use]
    pub fn start(&self) -> usize {
        self.span().0
    }

    /// `m.end()`, in code points.
    #[must_use]
    pub fn end(&self) -> usize {
        self.span().1
    }

    /// `m.span()`, in code points.
    #[must_use]
    pub fn span(&self) -> (usize, usize) {
        self.whole.unwrap_or_else(|| {
            let (s, e) = self.byte_span();
            (self.char_index(s), self.char_index(e))
        })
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

fn is_octal(c: char) -> bool {
    ('0'..='7').contains(&c)
}

fn octal_char(v: u32) -> char {
    u8::try_from(v & 0xff).map_or('\0', char::from)
}

/// `re._parser.parse_template` (Python 3.12) for a str template: `\g<name>` and `\g<digits>` (ASCII digits only),
/// `\0` with up to two more octal digits, `\1`..`\99` as group references, three octal digits (first 0-3) as an
/// octal escape, the escapes `\a \b \f \n \r \t \v \\`, and an error for any other `\` + ASCII letter. The
/// errors are Python's, with its messages and positions (an index into the template); a `\g<name>` of a group
/// the pattern lacks is an `IndexError`, so [`ErrorKind::Index`].
fn parse_template(template: &str, re: &PyRegex) -> Result<Vec<TemplatePart>, PyReError> {
    let chars: Vec<char> = template.chars().collect();
    let lone = parse::ends_with_lone_backslash(&chars).then(|| chars.len() - 1);
    let mut t = TemplateParser {
        chars,
        pos: 0,
        hi: 0,
    };
    let out = t.run(re);
    // the tokenizer raises it when the token before the backslash is read, over any error that comes later
    if let Some(l) = lone
        && t.hi.max(t.pos) >= l
    {
        return Err(PyReError::new(ErrorKind::Syntax, "bad escape (end of pattern)").at(l));
    }
    out
}

struct TemplateParser {
    chars: Vec<char>,
    pos: usize,
    hi: usize,
}

impl TemplateParser {
    fn error(&self, msg: impl Into<String>, offset: usize) -> PyReError {
        PyReError::new(ErrorKind::Syntax, msg).at(self.pos.saturating_sub(offset))
    }

    fn bump(&mut self) -> Option<char> {
        let c = self.chars.get(self.pos).copied()?;
        self.pos += 1;
        self.hi = self.hi.max(self.pos);
        Some(c)
    }

    /// The next token: a character, or a backslash and the character after it.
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

    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }

    /// `getuntil('>', "group name")`.
    fn group_name(&mut self) -> Result<String, PyReError> {
        let mut name = String::new();
        let mut len = 0usize;
        loop {
            let Some(tok) = self.token() else {
                return Err(if name.is_empty() {
                    self.error("missing group name", 0)
                } else {
                    self.error("missing >, unterminated name", len)
                });
            };
            if tok == ">" {
                if name.is_empty() {
                    return Err(self.error("missing group name", 1));
                }
                return Ok(name);
            }
            len += tok.chars().count();
            name.push_str(&tok);
        }
    }

    fn run(&mut self, re: &PyRegex) -> Result<Vec<TemplatePart>, PyReError> {
        let mut parts: Vec<TemplatePart> = Vec::new();
        let mut text = String::new();
        while let Some(this) = self.token() {
            let mut cs = this.chars();
            if cs.next() != Some('\\') {
                text.push_str(&this);
                continue;
            }
            let Some(c) = cs.next() else {
                continue;
            };
            match c {
                'g' => {
                    if self.peek() != Some('<') {
                        return Err(self.error("missing <", 0));
                    }
                    self.bump();
                    let name = self.group_name()?;
                    let len = name.chars().count();
                    let idx = if name.chars().all(|x| x.is_ascii_digit()) {
                        let n = parse::py_int(&name)?;
                        if n >= 1_073_741_823 {
                            return Err(self.error(format!("invalid group reference {n}"), len + 1));
                        }
                        usize::try_from(n).unwrap_or(usize::MAX)
                    } else {
                        if !pystr::is_identifier(&name) {
                            return Err(self.error(
                                format!("bad character in group name {}", pystr::repr(&name)),
                                len + 1,
                            ));
                        }
                        match re.group_index(&name) {
                            Some(k) => k,
                            None => {
                                return Err(PyReError::new(
                                    ErrorKind::Index,
                                    format!("unknown group name {}", pystr::repr(&name)),
                                ));
                            }
                        }
                    };
                    self.add_group(re, &mut parts, &mut text, idx, len + 1)?;
                }
                '0' => {
                    let mut v = 0;
                    for _ in 0..2 {
                        match self.peek() {
                            Some(d) if is_octal(d) => {
                                v = v * 8 + (u32::from(d) - u32::from('0'));
                                self.bump();
                            }
                            _ => break,
                        }
                    }
                    text.push(octal_char(v));
                }
                '1'..='9' => {
                    let mut digits = String::from(c);
                    let mut octal = false;
                    if let Some(d) = self.peek().filter(char::is_ascii_digit) {
                        digits.push(d);
                        self.bump();
                        if is_octal(c)
                            && is_octal(d)
                            && let Some(e) = self.peek().filter(|&e| is_octal(e))
                        {
                            digits.push(e);
                            self.bump();
                            octal = true;
                            let v = u32::from_str_radix(&digits, 8).unwrap_or(u32::MAX);
                            if v > 0o377 {
                                return Err(self.error(
                                    format!(
                                        "octal escape value \\{digits} outside of range 0-0o377"
                                    ),
                                    digits.len() + 1,
                                ));
                            }
                            text.push(octal_char(v));
                        }
                    }
                    if !octal {
                        let idx = usize::try_from(parse::py_int(&digits)?).unwrap_or(usize::MAX);
                        self.add_group(re, &mut parts, &mut text, idx, digits.len())?;
                    }
                }
                'a' => text.push('\u{7}'),
                'b' => text.push('\u{8}'),
                'f' => text.push('\u{c}'),
                'n' => text.push('\n'),
                'r' => text.push('\r'),
                't' => text.push('\t'),
                'v' => text.push('\u{b}'),
                '\\' => text.push('\\'),
                c if c.is_ascii_alphabetic() => {
                    return Err(self.error(format!("bad escape \\{c}"), 2));
                }
                c => {
                    text.push('\\');
                    text.push(c);
                }
            }
        }
        flush(&mut parts, &mut text);
        Ok(parts)
    }

    fn add_group(
        &self,
        re: &PyRegex,
        parts: &mut Vec<TemplatePart>,
        text: &mut String,
        idx: usize,
        offset: usize,
    ) -> Result<(), PyReError> {
        if idx > re.groups {
            return Err(self.error(format!("invalid group reference {idx}"), offset));
        }
        flush(parts, text);
        parts.push(TemplatePart::Group(idx));
        Ok(())
    }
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
