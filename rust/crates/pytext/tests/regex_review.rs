//! Cases the review of `pytext` found, each checked against Python 3.12.3: comments with an escaped `)`,
//! case-insensitive sets above U+FFFF, replacement templates, search over large text, large repeats.

// The helpers are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints.
#![allow(clippy::unwrap_used, clippy::expect_used)]

mod common;

use std::time::{Duration, Instant};

use common::python_sets::SETS;
use pytext::{ErrorKind, Flags, PyRegex};

fn re(pattern: &str) -> PyRegex {
    PyRegex::from_flag_bits(pattern, 0).unwrap()
}

#[test]
fn a_comment_skips_the_character_after_a_backslash() {
    // Python 3.12.3: (?#\)[)] matches "]" at 0; (?#a\)b)c finds "c" at 1; an unterminated one is an error
    let m = re(r"(?#\)[)]").search("]c").unwrap().unwrap();
    assert_eq!(m.span(), (0, 1));
    let m = re(r"(?#a\)b)c").search("]c").unwrap().unwrap();
    assert_eq!(m.span(), (1, 2));
    let e = PyRegex::from_flag_bits(r"(?#\)", 0).unwrap_err();
    assert_eq!(e.kind, ErrorKind::Syntax);
    let e = PyRegex::from_flag_bits("(?#a\\", 0).unwrap_err();
    assert_eq!(e.kind, ErrorKind::Syntax);
}

#[test]
fn ignore_case_sets_above_ffff_follow_optimize_charset() {
    // Python's fullmatch of one character, for every character that has a case, both sides of every edge of the
    // expected ranges, and every 251st code point
    let mut sample: Vec<u32> = (0..=0x10FFFF_u32)
        .filter(|&cp| {
            char::from_u32(cp).is_some_and(|c| {
                c.to_lowercase().ne(std::iter::once(c)) || c.to_uppercase().ne(std::iter::once(c))
            })
        })
        .collect();
    sample.extend((0..=0x10FFFF_u32).step_by(251));
    for &(_, ranges) in SETS {
        for &(a, b) in ranges {
            sample.extend([a.saturating_sub(1), a, b, b.saturating_add(1)]);
        }
    }
    sample.sort_unstable();
    sample.dedup();
    for &(pattern, ranges) in SETS {
        let rx = PyRegex::from_flag_bits(pattern, 2).unwrap_or_else(|e| panic!("{pattern}: {e}"));
        for &cp in &sample {
            let Some(c) = char::from_u32(cp) else {
                continue;
            };
            let want = ranges.iter().any(|&(a, b)| a <= cp && cp <= b);
            let got = rx.fullmatch(&c.to_string()).unwrap().is_some();
            assert_eq!(got, want, "{pattern} against U+{cp:04X}");
        }
    }
    // the two cases of the review
    let rx = PyRegex::from_flag_bits(r"[\U00010400x]", 2).unwrap();
    assert!(
        rx.fullmatch("\u{10400}").unwrap().is_none(),
        "an upper-case literal above U+FFFF folds to nothing"
    );
    assert!(rx.fullmatch("\u{10428}").unwrap().is_none());
    assert!(rx.fullmatch("X").unwrap().is_some());
    let rx = PyRegex::from_flag_bits(r"[\u0200-\U00010400]", 2).unwrap();
    assert!(
        rx.fullmatch("\u{149}").unwrap().is_some(),
        "RANGE_UNI_IGNORE: upper(lower(ch)) is in the range"
    );
}

#[test]
fn replacement_templates_as_parse_template() {
    let two = re("(a)(b)");
    let ok = |t: &str, want: &str| assert_eq!(two.sub("ab", t, 0).unwrap(), want, "template {t:?}");
    let bad = |t: &str| {
        assert_eq!(
            two.sub("ab", t, 0).unwrap_err().kind,
            ErrorKind::Syntax,
            "template {t:?}"
        )
    };
    ok(r"\012", "\n");
    ok(r"\01", "\u{1}");
    ok(r"\101", "A");
    ok(r"\177", "\u{7f}");
    ok(r"\0", "\0");
    ok(r"\00", "\0");
    ok(r"\000", "\0");
    ok(r"\0123", "\n3");
    ok(r"\08", "\u{0}8");
    ok(r"\08a", "\u{0}8a");
    ok(r"\1", "a");
    ok(r"\g<01>", "a");
    ok(r"\g<2>", "b");
    ok(r"\.", r"\.");
    bad(r"\g<+1>");
    bad(r"\g<1 >");
    bad(r"\g< 1>");
    bad("\\g<\u{663}>");
    bad(r"\g<1_0>");
    bad(r"\g<-1>");
    bad(r"\g<>");
    bad(r"\g<1");
    bad(r"\g1");
    bad(r"\g<3>");
    // an unknown group name is an IndexError in Python, not an re.error
    for t in [r"\g<a>", "\\g<\u{e9}>"] {
        assert_eq!(
            two.sub("ab", t, 0).unwrap_err().kind,
            ErrorKind::Index,
            "template {t:?}"
        );
    }
    bad(r"\g<a\>>");
    bad(r"\10");
    bad(r"\12");
    bad(r"\18");
    bad(r"\19");
    bad(r"\400");
    bad(r"\777");
    bad(r"\3");
    bad(r"\8");
    bad(r"\q");
    bad("x\\");
    // a named group by name, and a group number above 9 with 11 groups: three octal digits are an octal escape
    let named = re("(?P<n>a)b");
    assert_eq!(named.sub("ab", r"[\g<n>]", 0).unwrap(), "[a]");
    let eleven = re(&format!("(a){}", "(b)".repeat(10)));
    let text = format!("a{}", "b".repeat(10));
    assert_eq!(eleven.sub(&text, r"\101", 0).unwrap(), "A");
    assert_eq!(eleven.sub(&text, r"\110", 0).unwrap(), "H");
    assert_eq!(eleven.sub(&text, r"\11", 0).unwrap(), "b");
}

/// Prose-like text of about `n` bytes.
fn prose(n: usize) -> String {
    let unit = "the quick brown fox jumps over the lazy dog, then naps. ";
    unit.repeat(n / unit.len() + 1)
}

#[test]
fn searching_large_text_is_not_cut_off_by_the_backtrack_limit() {
    // Python returns None for these; a per-call limit made fancy-regex fail with BacktrackLimit
    let big = "ab".repeat(1_000_000);
    let started = Instant::now();
    let rx = re("a$");
    assert!(rx.uses_fancy_regex());
    assert!(rx.search(&big).unwrap().is_none());
    let text = prose(800_000);
    assert!(re(r"\bzz\b").search(&text).unwrap().is_none());
    assert!(re(r"(?<=x)zz").search(&text).unwrap().is_none());
    // a match at the very end is found too
    let rx = re(r"b$");
    let m = rx.search(&big).unwrap().unwrap();
    assert_eq!(m.span(), (1_999_999, 2_000_000));
    assert!(
        started.elapsed() < Duration::from_secs(60),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn a_catastrophic_pattern_still_hits_the_backtrack_limit_quickly() {
    let started = Instant::now();
    let rx = PyRegex::with_backtrack_limit(r"(a+)+\b\1?b", Flags::NONE, 100_000).unwrap();
    let e = rx.search(&"a".repeat(64)).unwrap_err();
    assert_eq!(e.kind, ErrorKind::BacktrackLimit);
    // the default limit as well
    let rx = re(r"(?:a|aa)+(?=c)\b$");
    let e = rx.search(&format!("{}b", "a".repeat(200))).err();
    assert!(e.is_none_or(|e| e.kind == ErrorKind::BacktrackLimit));
    assert!(
        started.elapsed() < Duration::from_secs(30),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn finditer_and_sub_over_large_text_take_linear_time() {
    // 300,000 matches over 1.8 million code points: counting code points from the start of the text for every
    // match would take minutes
    let text = "\u{e9}x ".repeat(600_000);
    let started = Instant::now();
    let rx = re(r"x");
    let all = rx.finditer(&text).unwrap();
    assert_eq!(all.len(), 600_000);
    assert_eq!(all[0].span(), (1, 2));
    assert_eq!(all[599_999].span(), (1_799_998, 1_799_999));
    let replaced = rx.sub(&text, "y", 0).unwrap();
    assert!(replaced.starts_with("\u{e9}y \u{e9}y"));
    assert!(
        started.elapsed() < Duration::from_secs(60),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn group_spans_of_matches_from_finditer_count_code_points() {
    let rx = re("(\u{e9}+)(b)");
    let text = "a\u{e9}\u{e9}b \u{1F600} \u{e9}b";
    let all = rx.finditer(text).unwrap();
    assert_eq!(all.len(), 2);
    assert_eq!(all[0].span(), (1, 4));
    assert_eq!(all[0].group_span(1), Some((1, 3)));
    assert_eq!(all[0].group_span(2), Some((3, 4)));
    assert_eq!(all[1].span(), (7, 9));
    assert_eq!(all[1].group_span(2), Some((8, 9)));
    // a group of a lookbehind lies before the match
    let rx = re("(?<=(\u{1F600}))b");
    let text = "\u{1F600}\u{1F600}b";
    let all = rx.finditer(text).unwrap();
    assert_eq!(all[0].span(), (2, 3));
    assert_eq!(all[0].group_span(1), Some((1, 2)));
}

#[test]
fn large_repeats_are_an_error_or_a_match_never_a_hang() {
    // time-boxed: each of these must come back (as an error where the Rust engine's size limit is passed)
    for pattern in [
        r"\w{1000}",
        r"(?:\w{100}){100}",
        r"(?:\w{1000}){1000}",
        r"\w{100000}",
        r"[a-z]{65535}",
    ] {
        for flags in [0, 2] {
            let started = Instant::now();
            let result = PyRegex::from_flag_bits(pattern, flags);
            assert!(
                started.elapsed() < Duration::from_secs(20),
                "{pattern} flags {flags} took {:?}",
                started.elapsed()
            );
            if let Err(e) = result {
                assert_eq!(e.kind, ErrorKind::Engine, "{pattern}: {e}");
            }
        }
    }
}
