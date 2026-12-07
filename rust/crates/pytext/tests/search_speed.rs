//! `search` over a megabyte for patterns that need `fancy-regex` (`\b`, lookarounds, `$`): the `regex` crate finds
//! the places where a match can start and `fancy-regex` checks only those (see `Prefilter` in `pyre/mod.rs`).
//! Without that a megabyte takes about 0.7 s in a release build and a minute in a debug build; the limit here is
//! generous for a debug build, so a pass means the work is about linear, not that the machine is fast.

#![allow(clippy::unwrap_used, clippy::expect_used)]

use std::time::{Duration, Instant};

use pytext::PyRegex;

const LIMIT: Duration = Duration::from_secs(4);

fn prose() -> String {
    "The quick brown fox jumps over the lazy dog, and keeps running far away from the farm. "
        .repeat(12_000)
}

fn timed<T>(what: &str, f: impl FnOnce() -> T) -> T {
    let start = Instant::now();
    let out = f();
    let took = start.elapsed();
    assert!(took < LIMIT, "{what} took {took:?}");
    out
}

#[test]
fn the_retry_patterns_scan_a_megabyte_in_linear_time() {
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
        assert!(timed("x", || re.search(&long).unwrap()).is_none());
        assert!(timed("prose", || re.search(&text).unwrap()).is_none());
    }
    // a match at the very end
    let end = format!("{long} the model REFUSED it");
    let m = timed("end", || refused.search(&end).unwrap()).unwrap();
    assert_eq!(m.span(), (1_000_005, 1_000_018));
    let end = format!("{long} status 503");
    let m = timed("end", || transient.search(&end).unwrap()).unwrap();
    assert_eq!(m.span(), (1_000_001, 1_000_011));
}

#[test]
fn typical_ignore_patterns_scan_prose_quickly() {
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
        timed(pattern, || re.search(&text).unwrap());
    }
}

#[test]
fn candidates_that_fail_the_check_still_give_the_right_answer() {
    // every `x` is a candidate for `\bx\b` and almost all fail; the answer is the same as Python's
    let re = PyRegex::from_flag_bits(r"\bx\b", 0).unwrap();
    // (a text that is all candidates makes the search give up the shortcut and run `fancy-regex` over the rest,
    // as it did before the shortcut: that costs seconds per megabyte in a debug build, so the text is shorter)
    let text = format!("{} x", "xx".repeat(50_000));
    let m = timed("candidates", || re.search(&text).unwrap()).unwrap();
    assert_eq!(m.span(), (100_001, 100_002));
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
