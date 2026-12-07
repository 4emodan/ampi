//! The `str` helpers against what Python 3.12.3 printed for the same inputs.

use pytext::strs::*;

#[test]
fn split_and_strip_use_python_whitespace() {
    // str.split() / strip(): U+001C-U+001F, U+0085, U+00A0, U+2003 and U+3000 are whitespace, U+200B is not
    let s = " \x1c\x1fa\u{a0}b\u{2003}\u{200b}c\u{3000}d\u{85} ";
    assert_eq!(split(s), ["a", "b", "\u{200b}c", "d"]);
    assert_eq!(strip(s), "a\u{a0}b\u{2003}\u{200b}c\u{3000}d");
    assert_eq!(strip("\u{200b} x \u{2028}\u{2029}"), "\u{200b} x");
    assert_eq!(lstrip("  x "), "x ");
    assert_eq!(rstrip("  x "), "  x");
    assert_eq!(split(""), Vec::<&str>::new());
    assert_eq!(split(" \t\n "), Vec::<&str>::new());
    assert_eq!(strip(""), "");
}

#[test]
fn splitlines_breaks() {
    assert_eq!(
        splitlines("a\r\nb\rc\x0bd\x0ce\x1cf\x1dg\x1eh\u{85}i\u{2028}j\u{2029}k\n\n"),
        ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", ""]
    );
    assert_eq!(splitlines("\n\n"), ["", ""]);
    assert_eq!(splitlines(""), Vec::<&str>::new());
    assert_eq!(splitlines("a\n"), ["a"]);
    assert_eq!(splitlines("\r\n\r\n"), ["", ""]);
    // U+001F is whitespace but not a line break
    assert_eq!(splitlines("a\x1fb"), ["a\x1fb"]);
    assert_eq!(splitlines("a\n\rb"), ["a", "", "b"]);
}

#[test]
fn lower_matches_python() {
    assert_eq!(lower("\u{130}"), "i\u{307}");
    assert_eq!(lower("\u{212a}"), "k");
    assert_eq!(lower("\u{391}\u{3a3}"), "\u{3b1}\u{3c2}", "final sigma");
    assert_eq!(lower("\u{3a3}"), "\u{3c3}", "a lone sigma is not final");
    assert_eq!(lower("\u{3a3}\u{391}"), "\u{3c3}\u{3b1}");
    assert_eq!(lower("A\u{3a3}."), "a\u{3c2}.");
    assert_eq!(lower("\u{391}\u{3a3}\u{391}"), "\u{3b1}\u{3c3}\u{3b1}");
    // characters Unicode 16 added cases for are unassigned in Python's 15.0 and stay
    assert_eq!(lower("\u{1c89}"), "\u{1c89}");
    assert_eq!(lower("\u{a7dc}"), "\u{a7dc}");
    assert_eq!(lower("ABC \u{c9}"), "abc \u{e9}");
}

#[test]
fn is_family_on_samples() {
    // expected values printed by Python 3.12.3
    assert!(str_isspace(" \t\u{a0}\u{2003}\x1c") && !str_isspace("") && !str_isspace(" a"));
    assert!(str_isalpha("a\u{e9}\u{3b1}") && !str_isalpha("a1") && !str_isalpha(""));
    assert!(str_isdecimal("12\u{663}") && !str_isdecimal("\u{b2}") && !str_isdecimal(""));
    assert!(str_isdigit("12\u{b2}") && !str_isdigit("\u{bd}"));
    assert!(str_isnumeric("\u{bd}\u{2167}") && !str_isnumeric("1a"));
    assert!(str_isalnum("a1\u{b2}") && !str_isalnum("a_1") && !str_isalnum(""));
    assert!(
        str_isprintable("")
            && str_isprintable("a b")
            && !str_isprintable("a\n")
            && !str_isprintable("\u{200b}")
    );
    assert!(
        str_isprintable(" ") && !str_isprintable("\u{a0}"),
        "only the ASCII space is a printable space"
    );
}

#[test]
fn visible_escapes_the_invisible() {
    let input = "a\u{200b}b\u{fe0f}\x00\n\t\u{378}\u{2028}\u{2029}\u{e000}\x7f\u{85}c\u{ad}\u{10fffd}\u{e0001} ";
    let want = "a\\u200bb\\ufe0f\\u0000\n\t\\u0378\\u2028\\u2029\\ue000\\u007f\\u0085c\\u00ad\\u10fffd\\ue0001 ";
    assert_eq!(visible(input), want);
    assert_eq!(visible("plain text"), "plain text");
}
