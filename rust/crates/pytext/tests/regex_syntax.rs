//! `PyRegex` accepts exactly the patterns Python 3.12.3's `re.compile` accepts, and refuses the others with the same
//! exception type, message and position, for verbose mode, scoped flags, `re.A`, atomic groups, possessive
//! quantifiers, conditionals, non-ASCII group names and the errors of the parser. The data (`common/python_syntax.rs`)
//! is made by `gen_python_syntax.py` from Python itself.

// The helpers are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints.
#![allow(clippy::unwrap_used, clippy::expect_used)]

mod common;

use common::python_syntax::SYNTAX_CASES;
use common::syntax::{Verdict, Want, check};
use pytext::{ErrorKind, PyRegex};

#[test]
fn every_generated_case_agrees_with_python() {
    let mut failures = Vec::new();
    let mut refused = Vec::new();
    for (pattern, flags, want) in SYNTAX_CASES {
        match check(pattern, *flags, want) {
            Ok(Verdict::Same) => {}
            Ok(Verdict::Refused(why)) => refused.push((pattern, why)),
            Err(e) => failures.push(e),
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} cases differ from Python:\n{}",
        failures.len(),
        SYNTAX_CASES.len(),
        failures
            .iter()
            .take(200)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
    // most of the cases are checked, not refused for a known difference
    assert!(
        refused.len() * 10 < SYNTAX_CASES.len(),
        "{} of {} cases refused",
        refused.len(),
        SYNTAX_CASES.len()
    );
    let accepted = SYNTAX_CASES
        .iter()
        .filter(|(_, _, w)| matches!(w, Want::Ok(..)))
        .count();
    assert!(accepted > 800 && SYNTAX_CASES.len() > 1500, "{accepted}");
}

fn err(pattern: &str, flags: u32) -> pytext::PyReError {
    PyRegex::from_flag_bits(pattern, flags).unwrap_err()
}

/// Python 3.12.3: (python exception, message, position) of each pattern the review named.
#[test]
fn the_errors_of_the_request() {
    let want: &[(&str, u32, &str, &str, Option<usize>)] = &[
        (
            "(?P<n>a)(?P<n>b)",
            0,
            "error",
            "redefinition of group name 'n' as group 2; was group 1",
            Some(12),
        ),
        ("(?P=n)", 0, "error", "unknown group name 'n'", Some(4)),
        (
            "(?L)a",
            0,
            "error",
            "bad inline flags: cannot use 'L' flag with a str pattern",
            Some(3),
        ),
        ("\\x4", 0, "error", "incomplete escape \\x4", Some(0)),
        (
            "(?au)",
            0,
            "error",
            "bad inline flags: flags 'a', 'u' and 'L' are incompatible",
            Some(4),
        ),
        (
            "(?i-i:a)",
            0,
            "error",
            "bad inline flags: flag turned on and off",
            Some(5),
        ),
        (
            "x{4294967295}",
            0,
            "OverflowError",
            "the repetition number is too large",
            None,
        ),
        (
            "(?a)(?u)",
            0,
            "ValueError",
            "ASCII and UNICODE flags are incompatible",
            None,
        ),
        (
            "a",
            4,
            "ValueError",
            "cannot use LOCALE flag with a str pattern",
            None,
        ),
        (
            "(?<=a*)",
            0,
            "error",
            "look-behind requires fixed-width pattern",
            None,
        ),
        (
            "(?<=a*)(",
            0,
            "error",
            "missing ), unterminated subpattern",
            Some(7),
        ),
        ("*\\", 0, "error", "bad escape (end of pattern)", Some(1)),
    ];
    for &(pattern, flags, exc, msg, pos) in want {
        let e = err(pattern, flags);
        assert_eq!(e.python_type(), Some(exc), "{pattern}");
        assert_eq!(e.message, msg, "{pattern}");
        assert_eq!(e.position, pos, "{pattern}");
    }
    // the kind that watch-spec turns into a crash, as Python's OverflowError is one
    assert_eq!(err("x{4294967295}", 0).kind, ErrorKind::Overflow);
    assert_eq!(err("x{4294967294}", 0).kind, ErrorKind::Engine);
}

#[test]
fn verbose_mode() {
    let re = |p: &str, f: u32| PyRegex::from_flag_bits(p, f).unwrap();
    // whitespace and comments are dropped outside a set, an escaped space or a space in a set is kept
    let m = re("(?x) a b # comment\n c", 0)
        .search("xabc")
        .unwrap()
        .unwrap();
    assert_eq!(m.span(), (1, 4));
    assert!(re("a\\ b", 64).search("a b").unwrap().is_some());
    assert!(re("[ ]b", 64).search(" b").unwrap().is_some());
    assert!(re("a b", 64).search("a b").unwrap().is_none());
    // `(?-x:` turns it off for a part of the pattern, `(?x:` on
    assert!(re("(?x)a(?-x: b) c", 0).search("a bc").unwrap().is_some());
    assert!(re("a(?x: b c)d", 0).search("abcd").unwrap().is_some());
    // the flag at the start of a later alternative applies from there
    assert!(re("(?x)a |b c", 0).search("bc").unwrap().is_some());
}

#[test]
fn scoped_flags_nest_and_override() {
    let re = |p: &str, f: u32| PyRegex::from_flag_bits(p, f).unwrap();
    let find = |r: &PyRegex, t: &str| r.search(t).unwrap().map(|m| m.span());
    assert_eq!(find(&re("(?i:a)b", 0), "Ab"), Some((0, 2)));
    assert_eq!(find(&re("(?i:a)b", 0), "AB"), None);
    assert_eq!(find(&re("(?-i:a)b", 2), "aB"), Some((0, 2)));
    assert_eq!(find(&re("(?-i:a)b", 2), "AB"), None);
    assert_eq!(find(&re("(?i:(?-i:a))", 0), "A"), None);
    assert_eq!(find(&re("(?i:(?-i:a)b)", 0), "aB"), Some((0, 2)));
    assert_eq!(find(&re("(?s:a.b)", 0), "a\nb"), Some((0, 3)));
    assert_eq!(find(&re("(?-s:a.b)", 16), "a\nb"), None);
    assert_eq!(find(&re("(?m:^b$)", 0), "a\nb\nc"), Some((2, 3)));
    assert_eq!(find(&re("(?ia:k)", 0), "\u{212a}"), None);
    assert_eq!(find(&re("(?i:k)", 0), "\u{212a}"), Some((0, 1)));
}

#[test]
fn ascii_mode_changes_classes_and_case_folding() {
    let re = |p: &str, f: u32| PyRegex::from_flag_bits(p, f).unwrap();
    let find = |r: &PyRegex, t: &str| r.search(t).unwrap().map(|m| m.span());
    assert_eq!(find(&re("(?a)\\w+", 0), "\u{e9}ab\u{e9}"), Some((1, 3)));
    assert_eq!(find(&re("\\w+", 0), "\u{e9}ab\u{e9}"), Some((0, 4)));
    assert_eq!(find(&re("\\w+", 256), "\u{e9}ab"), Some((1, 3)));
    assert_eq!(find(&re("(?a)\\d", 0), "\u{663}"), None);
    assert_eq!(find(&re("(?a)\\s", 0), "\u{a0}"), None);
    assert_eq!(find(&re("(?a)\\s", 0), "\u{1c}"), None);
    assert_eq!(find(&re("\\s", 0), "\u{1c}"), Some((0, 1)));
    assert_eq!(find(&re("(?a)\\bx", 0), "\u{e9}x"), Some((1, 2)));
    assert_eq!(find(&re("(?ai)k", 0), "\u{212a}"), None);
    assert_eq!(find(&re("(?ai)k", 0), "K"), Some((0, 1)));
    assert_eq!(find(&re("(?i)k", 0), "\u{212a}"), Some((0, 1)));
    assert_eq!(find(&re("(?ai)[a-z]", 0), "\u{17f}"), None);
    // Python's `search` tests the first character against a copy of the leading set made under the flags of the
    // whole pattern (ASCII here), `match` and `fullmatch` do not
    let r = re("(?a)(?u:\\w)", 0);
    assert_eq!(find(&r, "\u{e9}"), None);
    assert_eq!(find(&r, "\u{e9}a"), Some((1, 2)));
    assert_eq!(r.match_("\u{e9}").unwrap().map(|m| m.span()), Some((0, 1)));
    assert_eq!(
        r.fullmatch("\u{e9}").unwrap().map(|m| m.span()),
        Some((0, 1))
    );
    assert_eq!(find(&re("(?a)(?u:[a-\\u00ff])", 0), "\u{e9}"), Some((0, 1)));
    // `re.A` with `re.U`, and `(?a)` with `re.U`, is a ValueError
    assert_eq!(err("a", 256 | 32).kind, ErrorKind::Value);
    assert_eq!(err("(?a)", 32).kind, ErrorKind::Value);
}

#[test]
fn atomic_groups_and_possessive_quantifiers() {
    let re = |p: &str| PyRegex::from_flag_bits(p, 0).unwrap();
    let find = |p: &str, t: &str| re(p).search(t).unwrap().map(|m| m.span());
    assert_eq!(find("(?>a+)a", "aaa"), None);
    assert_eq!(find("(?>a+)b", "aaab"), Some((0, 4)));
    assert_eq!(find("(?>a|ab)c", "abc"), None);
    assert_eq!(find("a*+a", "aaa"), None);
    assert_eq!(find("a++b", "aab"), Some((0, 3)));
    assert_eq!(find("a?+a", "a"), None);
    assert_eq!(find("a{1,2}+a", "aa"), None);
    assert_eq!(find("a{1,2}+a", "aaa"), Some((0, 3)));
    // `x*+*` and `x*+?` repeat a repeat
    assert_eq!(err("a*+*", 0).message, "multiple repeat");
    assert_eq!(err("a*+?", 0).message, "multiple repeat");
}

#[test]
fn conditionals() {
    let re = |p: &str| PyRegex::from_flag_bits(p, 0).unwrap();
    let find = |p: &str, t: &str| re(p).search(t).unwrap().map(|m| m.span());
    assert_eq!(find("(a)?(?(1)b|c)", "ab"), Some((0, 2)));
    assert_eq!(find("(a)?(?(1)b|c)", "ac"), Some((1, 2)));
    assert_eq!(find("(?P<n>a)?(?(n)b|c)", "c"), Some((0, 1)));
    assert_eq!(find("(a)?(?(1)b)", "a"), Some((0, 0)));
    assert_eq!(find("(a)?(?(1)b)", "x"), Some((0, 0)));
    assert_eq!(
        err("(?(1)a|b)(c)(?(1)x|y|z)", 0).message,
        "conditional backref with more than two branches"
    );
    assert_eq!(err("(?(0)a)", 0).message, "bad group number");
    assert_eq!(err("(a)(?(2)b)", 0).message, "invalid group reference 2");
    assert_eq!(err("(a)(?(2)b)", 0).position, Some(6));
    // a conditional on a group that is still open or defined later is a known difference
    for p in ["(a(?(1)b|c))", "(?(1)a|b)(c)"] {
        let e = err(p, 0);
        assert_eq!(e.kind, ErrorKind::Unsupported, "{p}");
    }
}

#[test]
fn group_names_are_python_identifiers() {
    let re = |p: &str| PyRegex::from_flag_bits(p, 0).unwrap();
    let r = re("(?P<\u{e9}>a)(?P=\u{e9})");
    assert_eq!(r.group_index("\u{e9}"), Some(1));
    assert!(r.search("aa").unwrap().is_some());
    assert!(re("(?P<a\u{b7}b>x)").search("x").unwrap().is_some());
    assert!(re("(?P<\u{4e2d}\u{6587}>x)").search("x").unwrap().is_some());
    // not identifiers: a digit or a combining mark first, a zero width space, a space, nothing
    for name in ["1a", "\u{301}a", "a\u{200b}b", "a b", ""] {
        let e = err(&format!("(?P<{name}>x)"), 0);
        assert_eq!(e.kind, ErrorKind::Syntax, "{name:?}");
    }
    let e = err("(?P<a\u{200b}b>x)", 0);
    assert_eq!(e.message, "bad character in group name 'a\\u200bb'");
    assert_eq!(e.position, Some(4));
    let e = err("(?P<\u{e9}>a)(?P<\u{e9}>b)", 0);
    assert_eq!(
        e.message,
        "redefinition of group name '\u{e9}' as group 2; was group 1"
    );
}

#[test]
fn template_errors_quote_like_python() {
    let re = PyRegex::from_flag_bits("(?P<n>a)", 0).unwrap();
    let e = re.sub("a", "\\g<m'x>", 0).unwrap_err();
    // not an identifier
    assert_eq!(e.kind, ErrorKind::Syntax);
    assert_eq!(e.message, "bad character in group name \"m'x\"");
    let e = re.sub("a", "\\g<m>", 0).unwrap_err();
    // Python raises IndexError here
    assert_eq!(e.kind, ErrorKind::Index);
    assert_eq!(e.message, "unknown group name 'm'");
    assert_eq!(e.python_type(), Some("IndexError"));
    let e = re.sub("a", "\\g<\u{e9}>", 0).unwrap_err();
    assert_eq!(e.message, "unknown group name '\u{e9}'");
    let e = re.sub("a", "\\g<a b>", 0).unwrap_err();
    assert_eq!(e.message, "bad character in group name 'a b'");
    assert_eq!(e.position, Some(3));
    let e = re.sub("a", "\\g<n\\>>", 0).unwrap_err();
    assert_eq!(e.message, "bad character in group name 'n\\\\>'");
    assert_eq!(re.sub("a", "[\\g<n>]", 0).unwrap(), "[a]");
}
