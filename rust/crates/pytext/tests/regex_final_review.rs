//! The cases of the final review of `pytext`, each checked against Python 3.12.3: possessive repeats, the
//! first-character test of `search` under scoped ASCII flags, repeated assertions, bad ranges, `\N{`, and the
//! work of the search shortcut.

// The helpers are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints.
#![allow(clippy::unwrap_used, clippy::expect_used)]

use pytext::{ErrorKind, PyRegex};

fn re(p: &str, f: u32) -> PyRegex {
    PyRegex::from_flag_bits(p, f).unwrap()
}

fn find(p: &str, f: u32, t: &str) -> Option<(usize, usize)> {
    re(p, f).search(t).unwrap().map(|m| m.span())
}

fn err(p: &str, f: u32) -> pytext::PyReError {
    PyRegex::from_flag_bits(p, f).unwrap_err()
}

#[test]
fn possessive_repeats_make_each_pass_atomic() {
    for (p, t) in [
        ("(?:a+){2}+", "aa"),
        ("(?:a+){2}+", "aaa"),
        ("(a+){2}+", "aaa"),
        ("(?:a+){2,}+", "aaa"),
        ("(?:a+){2}+b", "aab"),
        ("(\\W+){2}+", "!!"),
        ("(?:a+){1,2}+a", "aaa"),
        ("(?:ab|a){2}+b", "abab"),
        ("(?:a|ab){2}+c", "abac"),
    ] {
        assert_eq!(find(p, 0, t), None, "{p} on {t:?}");
    }
    assert_eq!(find("(?:a+)++", 0, "aa"), Some((0, 2)));
}

#[test]
fn a_group_scoped_to_ascii_changes_what_search_finds_first() {
    // the leading set is copied into the info block under the flags of the whole pattern
    assert_eq!(find("(?a:\\W)\\w", 0, "\u{e9}a"), None);
    assert_eq!(find("(?a:\\W)\\b", 0, "\u{e9} "), None);
    assert_eq!(
        find("(?ia:\\W)\\w", 8, "\u{17f}ax \u{1d538}K"),
        Some((3, 5))
    );
    // `match` does not use it
    let r = re("(?a:\\W)\\w", 0);
    assert_eq!(r.match_("\u{e9}a").unwrap().map(|m| m.span()), Some((0, 2)));
}

#[test]
fn a_repeated_assertion_in_a_group() {
    assert_eq!(find("(?:\\A){0}a", 0, "a"), Some((0, 1)));
    assert_eq!(find("(?:^){0}b", 0, "b"), Some((0, 1)));
    assert_eq!(find("b(?:\\Z){0}", 0, "b"), Some((0, 1)));
    assert_eq!(find("(?:\\A)?+a", 0, "a"), Some((0, 1)));
    assert_eq!(find("(?:^)*+a", 0, "a"), Some((0, 1)));
    assert_eq!(find("(?:\\Z)?+", 0, "ab"), Some((0, 0)));
    assert_eq!(find("(?:\\A)+a", 0, "a"), Some((0, 1)));
    let m = re("(?:(?=(a)))?+a", 0).search("a").unwrap().unwrap();
    assert_eq!((m.span(), m.group_span(1)), ((0, 1), Some((0, 1))));
}

#[test]
fn a_bad_range_names_the_two_tokens() {
    for (p, msg, pos) in [
        ("[a-\\01]", "bad character range a-\\0", 2),
        ("[\\x42-\\x41]", "bad character range \\x-\\x", 5),
        ("[\\101-\\100]", "bad character range \\1-\\1", 5),
        ("[z-\\0777]", "bad character range z-\\0", 3),
        ("[\\u00e9-\\x41]", "bad character range \\u-\\x", 7),
    ] {
        let e = err(p, 0);
        assert_eq!((e.message.as_str(), e.position), (msg, Some(pos)), "{p}");
    }
}

#[test]
fn a_named_escape_is_refused_at_once() {
    // not a later syntax error, nor the ValueError of re.L: Python looks the name up where it stands
    for (p, f) in [
        ("\\N{x}(", 0),
        ("\\N{x}a{2,1}", 0),
        ("\\N{DIGIT ONE}", 4),
        ("[\\N{x}-a", 0),
        ("(\\N{x}", 0),
    ] {
        assert_eq!(err(p, f).kind, ErrorKind::Unsupported, "{p}");
    }
    // an error before it is Python's
    assert_eq!(err("a{2,1}\\N{x}", 0).kind, ErrorKind::Syntax);
}

/// `\b(?:a|aa(?=a))*c|\ba` on a run of `a` and a long tail: Python and the plain engine give (0, 1); a check of
/// the search shortcut that runs out of its small budget must hand the search to the plain engine, not fail.
#[test]
fn a_check_that_runs_out_of_budget_falls_back() {
    let r = re("\\b(?:a|aa(?=a))*c|\\ba", 0);
    for n in [18, 22, 26] {
        let text = format!("{} {}", "a".repeat(n), "x".repeat(50_000));
        assert_eq!(
            r.search(&text).unwrap().map(|m| m.span()),
            Some((0, 1)),
            "{n}"
        );
    }
    let (checks, give_ups) = r.search_shortcut_stats().unwrap();
    assert!(checks >= 1);
    assert!(give_ups >= 1, "the check of the first start has to give up");
}

/// The work of the shortcut, counted: a megabyte with no candidate start makes no check at all, and prose with
/// the pattern's words makes about one per word, so the time is linear (a clock would only measure the machine).
#[test]
fn the_shortcut_checks_only_candidates() {
    let transient = re(
        "usage limit|rate limit|overloaded|not reachable|timed? ?out|temporar|try again|network|connection|\\b(?:HTTP|status)\\s*5\\d\\d\\b",
        34,
    );
    let long = "x".repeat(1_000_000);
    assert!(transient.search(&long).unwrap().is_none());
    assert_eq!(transient.search_shortcut_stats(), Some((0, 0)));
    // 300 candidates of `\b(?:HTTP|status)\s*5\d\d\b` that all fail the check
    let text = "HTTP 500x ".repeat(300);
    assert!(transient.search(&text).unwrap().is_none());
    assert_eq!(transient.search_shortcut_stats(), Some((300, 0)));
    // ... and one that passes
    let text = format!("{text}status 503");
    assert_eq!(
        transient.search(&text).unwrap().map(|m| m.span()),
        Some((3_000, 3_010))
    );
}
