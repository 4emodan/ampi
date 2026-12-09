//! `search` over a megabyte for patterns that need `fancy-regex` (`\b`, lookarounds, `$`): the `regex` crate finds
//! the places where a match can start and `fancy-regex` checks only those (see `Prefilter` in `pyre/mod.rs`).
//! Without that a megabyte takes about 0.7 s in a release build and a minute in a debug build. The tests count
//! the work (the checks made and the searches that gave the shortcut up) instead of timing it, so they do not
//! depend on the machine or the build.

#![allow(clippy::unwrap_used, clippy::expect_used)]

use pytext::PyRegex;

fn prose() -> String {
    "The quick brown fox jumps over the lazy dog, and keeps running far away from the farm. "
        .repeat(12_000)
}

/// Searches `text` and returns the result with the checks made and the shortcuts given up by this search.
fn counted(re: &PyRegex, text: &str) -> (Option<(usize, usize)>, usize, usize) {
    let (c0, g0) = re.search_shortcut_stats().unwrap();
    let found = re.search(text).unwrap().map(|m| m.span());
    let (c1, g1) = re.search_shortcut_stats().unwrap();
    (found, c1 - c0, g1 - g0)
}

#[test]
fn the_retry_patterns_check_nothing_on_a_megabyte_without_candidates() {
    // `engine.TRANSIENT` and `engine.REFUSED` of the watcher engine, with re.I
    let transient = PyRegex::from_flag_bits(
        r"usage limit|rate limit|overloaded|not reachable|timed? ?out|temporar|try again|network|connection|\b(?:HTTP|status)\s*5\d\d\b",
        34,
    )
    .unwrap();
    let refused = PyRegex::from_flag_bits(
        r"usage policy|content[ -](?:filter|polic)|violat\w* (?:our|the|\w+'s) [\w ]*polic|stop_reason\W{0,4}refusal|\b(?:model|claude) (?:refused|declined)\b",
        34,
    )
    .unwrap();
    assert!(transient.uses_fancy_regex());
    let long = "x".repeat(1_000_000);
    let text = prose();
    for re in [&transient, &refused] {
        assert_eq!(counted(re, &long), (None, 0, 0));
        assert_eq!(counted(re, &text), (None, 0, 0));
    }
    // a match at the very end: one check, which passes
    let end = format!("{long} the model REFUSED it");
    assert_eq!(
        counted(&refused, &end),
        (Some((1_000_005, 1_000_018)), 1, 0)
    );
    let end = format!("{long} status 503");
    assert_eq!(
        counted(&transient, &end),
        (Some((1_000_001, 1_000_011)), 1, 0)
    );
}

#[test]
fn typical_ignore_patterns_make_few_checks_on_prose() {
    let text = prose();
    for pattern in [
        r"^\s*(?:ad|sponsored)\b.*$",
        r"\bsponsored\b",
        r"(?<!\w)cookie(?!\w)",
        r"\bfarm\b.*\bmissing\b",
        r"promo(?:tion)?\b",
        r"\d+ comments$",
    ] {
        let re = PyRegex::from_flag_bits(pattern, 2).unwrap();
        let (found, checks, give_ups) = counted(&re, &text);
        assert_eq!(found, None, "{pattern}");
        assert_eq!(give_ups, 0, "{pattern}");
        assert!(checks < 100, "{pattern}: {checks} checks");
    }
}

#[test]
fn candidates_that_fail_the_check_still_give_the_right_answer() {
    // every `x` is a candidate for `\bx\b` and almost all fail: the search gives the shortcut up after a bounded
    // number of checks and the answer is the same as Python's
    let re = PyRegex::from_flag_bits(r"\bx\b", 0).unwrap();
    let text = format!("{} x", "xx".repeat(50_000));
    let (found, checks, give_ups) = counted(&re, &text);
    assert_eq!(found, Some((100_001, 100_002)));
    assert_eq!(give_ups, 1);
    assert!(checks <= 256 + text.len() / 32 + 1, "{checks}");
    // groups and a lookbehind: the check sees the characters before the start
    let re = PyRegex::from_flag_bits(r"(?<=ab)(c)\b", 0).unwrap();
    let m = re.search("xabcab abc").unwrap().unwrap();
    assert_eq!((m.span(), m.group_span(1)), ((9, 10), Some((9, 10))));
    // a start at 0, and a multi-byte character before the start
    let re = PyRegex::from_flag_bits("\\b\u{e9}", 0).unwrap();
    assert_eq!(re.search("\u{e9}").unwrap().unwrap().span(), (0, 1));
    let re = PyRegex::from_flag_bits(r"(?<!\w)b", 0).unwrap();
    assert_eq!(re.search("\u{e9}b b").unwrap().unwrap().span(), (3, 4));
    // finditer, which searches on from each match
    let re = PyRegex::from_flag_bits(r"\b\d+\b", 0).unwrap();
    let spans: Vec<_> = re
        .finditer("1 22 a3 333 4b 5")
        .unwrap()
        .iter()
        .map(pytext::PyMatch::span)
        .collect();
    assert_eq!(spans, [(0, 1), (2, 4), (8, 11), (15, 16)]);
}
