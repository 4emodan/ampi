//! `PyRegex` against results Python 3.12.3 gave (`tests/common/python_cases.rs`, written by
//! `tests/gen_python_cases.py`), and the refusals: what Python rejects must be an error, and what it accepts but
//! cannot be translated must be an error too, never a different regex.

mod common;

use common::python_cases::{FINDITER_CASES, FULLMATCH_CASES, SEARCH_CASES, SPLIT_CASES, SUB_CASES};
use pytext::{ErrorKind, PyMatch, PyRegex};

type Groups = [Option<&'static str>];

fn shape<'a>(m: &'a PyMatch<'_>) -> (usize, usize, Vec<Option<&'a str>>) {
    let (s, e) = m.span();
    (s, e, m.groups())
}

fn expect(m: Option<PyMatch<'_>>, want: Option<(usize, usize, &Groups)>, what: &str) {
    match (m, want) {
        (None, None) => {}
        (Some(m), Some((s, e, g))) => {
            let (gs, ge, gg) = shape(&m);
            assert_eq!((gs, ge), (s, e), "{what}");
            assert_eq!(gg, g.to_vec(), "{what}: groups");
        }
        (got, want) => {
            let got = got.as_ref().map(|m| {
                let (s, e, g) = shape(m);
                format!("({s}, {e}, {g:?})")
            });
            panic!("{what}: got {got:?} want {want:?}")
        }
    }
}

#[test]
fn search_cases_from_python() {
    assert!(SEARCH_CASES.len() > 150);
    // Patterns Python accepts that are refused by design (a capturing group that can match empty inside a loop).
    let mut refused: Vec<&str> = Vec::new();
    for &(pattern, flags, text, want) in SEARCH_CASES {
        let re = match PyRegex::from_flag_bits(pattern, flags) {
            Ok(re) => re,
            Err(e) if e.kind == ErrorKind::Unsupported => {
                if !refused.contains(&pattern) {
                    refused.push(pattern);
                }
                continue;
            }
            Err(e) => panic!("{pattern:?}: {e}"),
        };
        expect(
            re.search(text).unwrap(),
            want,
            &format!("search {pattern:?} flags {flags} in {text:?}"),
        );
    }
    assert_eq!(
        refused,
        ["(a*)+"],
        "the patterns refused as Unsupported are exactly this list"
    );
}

#[test]
fn fullmatch_cases_from_python() {
    for &(pattern, text, want) in FULLMATCH_CASES {
        let re = PyRegex::new(pattern, pytext::Flags::NONE).unwrap();
        expect(
            re.fullmatch(text).unwrap(),
            want,
            &format!("fullmatch {pattern:?} {text:?}"),
        );
    }
}

#[test]
fn sub_cases_from_python() {
    for &(pattern, flags, repl, text, want) in SUB_CASES {
        let re = PyRegex::from_flag_bits(pattern, flags).unwrap();
        assert_eq!(
            re.sub(text, repl, 0).unwrap(),
            want,
            "sub {pattern:?} -> {repl:?} in {text:?}"
        );
    }
    // count
    let re = PyRegex::from_flag_bits("a", 0).unwrap();
    assert_eq!(re.sub("aaaa", "b", 2).unwrap(), "bbaa");
    // a bad template is an error as in Python (re.error: bad escape \q)
    assert_eq!(re.sub("a", "\\q", 0).unwrap_err().kind, ErrorKind::Syntax);
    assert_eq!(re.sub("a", "\\2", 0).unwrap_err().kind, ErrorKind::Syntax);
    // sub_with: a function of the match
    let re = PyRegex::from_flag_bits(r"\d+", 0).unwrap();
    let out = re
        .sub_with("a1b22", 0, |m| format!("<{}>", m.as_str().len()))
        .unwrap();
    assert_eq!(out, "a<1>b<2>");
}

#[test]
fn finditer_cases_from_python() {
    for &(pattern, flags, text, want) in FINDITER_CASES {
        let re = PyRegex::from_flag_bits(pattern, flags).unwrap();
        let got = re.finditer(text).unwrap();
        assert_eq!(got.len(), want.len(), "finditer {pattern:?} in {text:?}");
        for (m, &(s, e, g)) in got.into_iter().zip(want) {
            expect(
                Some(m),
                Some((s, e, g)),
                &format!("finditer {pattern:?} in {text:?}"),
            );
        }
    }
}

#[test]
fn split_cases_from_python() {
    for &(pattern, text, want) in SPLIT_CASES {
        let re = PyRegex::from_flag_bits(pattern, 0).unwrap();
        assert_eq!(
            re.split(text).unwrap(),
            want.to_vec(),
            "split {pattern:?} {text:?}"
        );
    }
}

#[test]
fn positions_are_code_points_not_bytes() {
    let re = PyRegex::from_flag_bits(r"b+", 0).unwrap();
    // "é" is 2 bytes, the emoji 4 bytes and 1 code point
    let m = re.search("\u{e9}\u{1F600}bb").unwrap().unwrap();
    assert_eq!(m.span(), (2, 4));
    assert_eq!(m.byte_span(), (6, 8));
    assert_eq!(m.group_span(0), Some((2, 4)));
}

#[test]
fn named_groups_and_flags_at_the_start() {
    let re = PyRegex::from_flag_bits(r"(?i)(?P<w>[a-z]+)-(?P<n>\d+)", 0).unwrap();
    assert_eq!(re.group_count(), 2);
    assert_eq!(re.group_index("n"), Some(2));
    assert_eq!(re.group_index("zz"), None);
    let m = re.search("x ABC-12").unwrap().unwrap();
    assert_eq!((m.group(1), m.group(2)), (Some("ABC"), Some("12")));
    // (?i) from the pattern and re.I from the flags are the same thing
    assert_eq!(re.flags().bits() & 2, 2);
}

#[test]
fn engine_choice_follows_the_pattern() {
    let plain = PyRegex::from_flag_bits(r"[a-z]+\d{2}", 0).unwrap();
    assert!(!plain.uses_fancy_regex());
    for pattern in [r"a(?=b)", r"(?<=a)b", r"(a)\1", r"\bx", r"\Bx", r"a$"] {
        assert!(
            PyRegex::from_flag_bits(pattern, 0)
                .unwrap()
                .uses_fancy_regex(),
            "{pattern}"
        );
    }
    // `$` with re.M is a line end the regex crate has too
    assert!(
        !PyRegex::from_flag_bits(r"a$", 8)
            .unwrap()
            .uses_fancy_regex()
    );
}

#[test]
fn patterns_that_python_rejects_are_errors() {
    for pattern in [
        "(",
        ")",
        "a)",
        "[a",
        "*a",
        "a**",
        "a{2}{3}",
        "+",
        "?a",
        "(?z)",
        r"\q",
        r"\8",
        r"(a)\2",
        r"\1",
        "(?P<1>a)",
        "(?P<n>a)(?P<n>b)",
        "(?P=n)",
        "[z-a]",
        r"[\d-z]",
        "(?<=a+)b",
        "(?<=a|bc)b",
        r"\xg",
        r"\x4",
        r"\u12",
        r"\U00110000",
        "a{2,1}",
        "^*",
        "$+",
        r"\b*",
        "(?i)a(?s)",
        "a(?i)",
        r"(\1)",
        r"\Z*",
        r"\B*",
        "x{3}{2}",
        "(?<a>x)",
        "(?P<n",
        "(?#",
        "(?P>x)",
        "[",
        "[]",
        "[^]",
    ] {
        let e = PyRegex::from_flag_bits(pattern, 0).expect_err(pattern);
        assert_eq!(e.kind, ErrorKind::Syntax, "{pattern}: {e}");
    }
    // a count too large for Python's matcher is an OverflowError
    assert_eq!(
        PyRegex::from_flag_bits("a{99999999999}", 0)
            .unwrap_err()
            .kind,
        ErrorKind::Overflow
    );
    // flags that cannot apply to a str pattern are a ValueError
    assert_eq!(
        PyRegex::from_flag_bits("a", 4).unwrap_err().kind,
        ErrorKind::Value
    );
}

#[test]
fn patterns_python_accepts_but_cannot_be_translated_are_errors() {
    // one pattern for each `Unsupported` entry of `KNOWN_DIFFERENCES`
    for pattern in [
        // named-escape
        r"\N{DIGIT ONE}",
        r"[\N{DIGIT ONE}]",
        // template-flag
        "(?t)a",
        // empty-capture-in-loop: Python keeps the empty last iteration
        "(a*)*",
        "(|a)+",
        "(a?){2,3}",
        // skipped-capture-in-loop
        "(?:(a)|b)*+c",
        "(?:(a)|b)++c",
        "(?:(a)|b)?+",
        "(?:(?:(a)|b)(?=c))+",
        "(?>(a)|b)+",
        // conditional-open-group
        "(?(1)a|b)(c)",
        "(a(?(1)b|c))",
        // limits
        &format!("{}a{}", "(".repeat(151), ")".repeat(151)),
    ] {
        let e = PyRegex::from_flag_bits(pattern, 0).expect_err(pattern);
        assert_eq!(e.kind, ErrorKind::Unsupported, "{pattern}: {e}");
    }
    // backreference-ignore-case: Python compares lower-cased characters
    assert_eq!(
        PyRegex::from_flag_bits(r"(a)\1", 2).unwrap_err().kind,
        ErrorKind::Unsupported
    );
    assert_eq!(
        PyRegex::from_flag_bits(r"(?i)(a)\1", 0).unwrap_err().kind,
        ErrorKind::Unsupported
    );
    // template-flag: re.T and re.DEBUG
    for bits in [1, 128] {
        assert_eq!(
            PyRegex::from_flag_bits("a", bits).unwrap_err().kind,
            ErrorKind::Unsupported,
            "flags {bits}"
        );
    }
    // large-repeat: the weight limit (a class repeated so often that the automaton is huge)
    for pattern in [r"\w{1000000}", r"\w{201}", r"(?:\w{100}){100}"] {
        let e = PyRegex::from_flag_bits(pattern, 0).expect_err(pattern);
        assert_eq!(e.kind, ErrorKind::Engine, "{pattern}: {e}");
    }
    assert!(PyRegex::from_flag_bits(r"\w{200}", 0).is_ok());
    // split-groups
    let e = PyRegex::from_flag_bits("(a)", 0)
        .unwrap()
        .split("bab")
        .unwrap_err();
    assert_eq!(e.kind, ErrorKind::Unsupported);
}

/// Everything that is left, in one place: the list is exactly this, and every entry is covered above or in
/// `empty_matching_patterns_refuse_to_iterate` and `the_backtrack_limit_is_an_error_not_a_hang`.
#[test]
fn the_known_differences_are_exactly_these() {
    let names: Vec<&str> = pytext::pyre::KNOWN_DIFFERENCES
        .iter()
        .map(|&(name, _)| name)
        .collect();
    assert_eq!(
        names,
        [
            "named-escape",
            "template-flag",
            "backreference-ignore-case",
            "empty-capture-in-loop",
            "skipped-capture-in-loop",
            "conditional-open-group",
            "large-repeat",
            "limits",
            "empty-matches",
            "split-groups",
            "backtrack-limit",
        ]
    );
    assert!(
        pytext::pyre::KNOWN_DIFFERENCES
            .iter()
            .all(|&(_, what)| !what.is_empty())
    );
}

/// What used to be refused and is supported now, one example of each.
#[test]
fn supported_constructs_are_not_refused() {
    for (pattern, bits) in [
        ("(?x) a b # comment\n c", 0),
        ("a b", 64),
        ("(?i:a)b", 0),
        ("(?-i:a)b", 2),
        ("(?ia:a)", 0),
        ("(?a)\\w", 0),
        ("\\w", 256),
        ("(?>a+)b", 0),
        ("a*+b", 0),
        ("a++b", 0),
        ("a?+", 0),
        ("a{1,2}+", 0),
        ("(a)?(?(1)b|c)", 0),
        ("(?P<n>a)(?(n)b|c)", 0),
        ("(?P<\u{e9}>a)", 0),
        ("(?=a)*", 0),
        ("(?!a)+", 0),
        ("(?<=a){2}b", 0),
    ] {
        PyRegex::from_flag_bits(pattern, bits)
            .unwrap_or_else(|e| panic!("{pattern:?} {bits}: {e}"));
    }
}

#[test]
fn empty_matching_patterns_refuse_to_iterate() {
    // Python 3.7+ lets an empty match follow a non-empty one (re.sub("x*", "-", "abxd") is "-a-b--d-"); the
    // port does not reproduce that, so sub and finditer refuse a pattern that can match empty
    for pattern in ["x*", "(a)?", r"\b", "^", "$", "(?=a)"] {
        let re = PyRegex::from_flag_bits(pattern, 0).unwrap();
        assert_eq!(
            re.finditer("abxd").unwrap_err().kind,
            ErrorKind::EmptyMatch,
            "{pattern}"
        );
        assert_eq!(
            re.sub("abxd", "-", 0).unwrap_err().kind,
            ErrorKind::EmptyMatch,
            "{pattern}"
        );
        // search, match and fullmatch are fine
        re.search("abxd").unwrap();
    }
}

#[test]
fn the_backtrack_limit_is_an_error_not_a_hang() {
    // (a+)+b on a long run of a: catastrophic for a backtracking engine; Python would run for ages
    let re = PyRegex::with_backtrack_limit(r"(a+)+\b\1?b", pytext::Flags::NONE, 10_000).unwrap();
    let e = re.search(&"a".repeat(64)).unwrap_err();
    assert_eq!(e.kind, ErrorKind::BacktrackLimit);
}

#[test]
fn user_patterns_of_web_change_ignore() {
    // watch_spec.py:555 compiles a user's `ignore` pattern; triggers.py:179 searches each line with re.I
    let re = PyRegex::from_flag_bits(r"^\s*(?:ad|sponsored)\b.*$", 2).unwrap();
    assert!(re.search("  SPONSORED link").unwrap().is_some());
    assert!(re.search("sponsoredx").unwrap().is_none());
    // Kelvin sign and long s fold as Python's re.I folds them
    let re = PyRegex::from_flag_bits(r"kelvin", 2).unwrap();
    assert!(re.search("\u{212A}ELVIN").unwrap().is_some());
    let re = PyRegex::from_flag_bits(r"passed", 2).unwrap();
    assert!(re.search("pa\u{17F}\u{17F}ed").unwrap().is_some());
    // a pattern with an unterminated group is refused (the watcher is refused at load)
    assert_eq!(
        PyRegex::from_flag_bits(r"(foo", 2).unwrap_err().kind,
        ErrorKind::Syntax
    );
}
