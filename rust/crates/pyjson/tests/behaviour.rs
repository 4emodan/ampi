//! Behaviour that the vector files do not pin. Every expected text below was produced by Python 3.12.3 (the
//! server's, run in WSL through `uv run --python 3.12.3`); the comment says what call it was.

// The helpers here are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints; the
// float literals are exact on purpose (they are the halves that exercise the rounding of `repr` and `format_g`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::excessive_precision)]

use pyjson::float::{format_g, repr};
use pyjson::{
    DumpError, DumpOptions, LoadErrorKind, PyInt, PyStr, Value, as_text, dumps, format_g_int, loads,
};

fn load_err(text: &str) -> String {
    loads(text).expect_err(text).to_string()
}

#[test]
fn float_repr_matches_python() {
    // repr(x) in Python
    let cases: &[(f64, &str)] = &[
        (1e16, "1e+16"),
        (1e15, "1000000000000000.0"),
        (123456789012345678.0, "1.2345678901234568e+17"),
        (0.0001, "0.0001"),
        (0.00001, "1e-05"),
        (5e-324, "5e-324"),
        (2.2250738585072014e-308, "2.2250738585072014e-308"),
        (f64::MAX, "1.7976931348623157e+308"),
        (1e22, "1e+22"),
        (1e21, "1e+21"),
        (1.5, "1.5"),
        (100.0, "100.0"),
        (9007199254740993.0, "9007199254740992.0"),
        (0.1, "0.1"),
        (1.0 / 3.0, "0.3333333333333333"),
        (2.0 / 3.0, "0.6666666666666666"),
        (1e23, "1e+23"),
        (8.41e21, "8.41e+21"),
        (4.35, "4.35"),
        (0.3, "0.3"),
        (-0.0, "-0.0"),
        (0.0, "0.0"),
        (f64::INFINITY, "inf"),
        (f64::NEG_INFINITY, "-inf"),
        // a tie between two shortest candidates: Python takes the even digit, Rust's own printing the odd one
        // (the exact value is 2056655888558458.25; found by a 60,000-value comparison with Python)
        (2056655888558458.25, "2056655888558458.2"),
        (-166913394244163.625, "-166913394244163.62"),
    ];
    for &(x, want) in cases {
        assert_eq!(repr(x), want, "repr({x:e})");
    }
    assert_eq!(repr(f64::NAN), "nan");
    assert_eq!(repr(-f64::NAN), "nan");
}

#[test]
fn format_g_matches_python() {
    // format(x, 'g') in Python
    let cases: &[(f64, &str)] = &[
        (5.0, "5"),
        (123456.5, "123456"),       // exact tie, even digit
        (1234565.0, "1.23456e+06"), // exact tie, even digit
        (0.00001234, "1.234e-05"),
        (1e-5, "1e-05"),
        (99999.95, "99999.9"),
        (999999.5, "1e+06"),
        (0.1 + 0.2, "0.3"),
        (1e15, "1e+15"),
        (100000.0, "100000"),
        (123456789.123456789, "1.23457e+08"),
        (5e-324, "4.94066e-324"),
        (f64::MAX, "1.79769e+308"),
        (-0.0, "-0"),
        (0.0, "0"),
        (0.0001, "0.0001"),
        (1e-4 / 10.0, "1e-05"),
        (2.5, "2.5"),
        (f64::INFINITY, "inf"),
        (f64::NEG_INFINITY, "-inf"),
    ];
    for &(x, want) in cases {
        assert_eq!(format_g(x), want, "format({x:e}, 'g')");
    }
    assert_eq!(format_g(f64::NAN), "nan");
    assert_eq!(format_g(-f64::NAN), "nan");
}

#[test]
fn format_g_of_ints_converts_to_float_first() {
    // format(n, 'g')
    let g = |s: &str| format_g_int(&PyInt::from_decimal(s).unwrap());
    assert_eq!(g("5").as_deref(), Some("5"));
    assert_eq!(
        g("1000000000000000000000000000000").as_deref(),
        Some("1e+30")
    );
    assert_eq!(
        g("-1000000000000000000000000000000").as_deref(),
        Some("-1e+30")
    );
    assert_eq!(g("123456789").as_deref(), Some("1.23457e+08"));
    // OverflowError: int too large to convert to float
    assert_eq!(g(&format!("1{}", "0".repeat(309))), None);
}

#[test]
fn indent_and_separators_as_python() {
    let v = loads(r#"{"a":[1,{"b":[]},{}],"c":"x"}"#).unwrap();
    // json.dumps(v, indent=2)
    let indented = dumps(
        &v,
        &DumpOptions {
            indent: Some(2),
            ..DumpOptions::default()
        },
    )
    .unwrap();
    assert_eq!(
        indented,
        "{\n  \"a\": [\n    1,\n    {\n      \"b\": []\n    },\n    {}\n  ],\n  \"c\": \"x\"\n}"
    );
    // json.dumps([1,[2,3]], indent=0)
    let v = loads("[1,[2,3]]").unwrap();
    assert_eq!(
        dumps(
            &v,
            &DumpOptions {
                indent: Some(0),
                ..DumpOptions::default()
            }
        )
        .unwrap(),
        "[\n1,\n[\n2,\n3\n]\n]"
    );
    // json.dumps([1,[2,3]], indent=2, separators=(";","="))
    let seps = DumpOptions {
        indent: Some(2),
        separators: Some((";".into(), "=".into())),
        ..DumpOptions::default()
    };
    assert_eq!(
        dumps(&v, &seps).unwrap(),
        "[\n  1;\n  [\n    2;\n    3\n  ]\n]"
    );
    // json.dumps({"a":1,"b":[1]}, indent=1, separators=(", ", ": ")): a space is left before each newline
    let v = loads(r#"{"a":1,"b":[1]}"#).unwrap();
    let o = DumpOptions {
        indent: Some(1),
        separators: Some((", ".into(), ": ".into())),
        ..DumpOptions::default()
    };
    assert_eq!(
        dumps(&v, &o).unwrap(),
        "{\n \"a\": 1, \n \"b\": [\n  1\n ]\n}"
    );
    // json.dumps({"b":1,"a":2}, sort_keys=True, separators=(",",":"))
    let v = loads(r#"{"b":1,"a":2}"#).unwrap();
    let o = DumpOptions {
        sort_keys: true,
        separators: Some((",".into(), ":".into())),
        ..DumpOptions::default()
    };
    assert_eq!(dumps(&v, &o).unwrap(), r#"{"a":2,"b":1}"#);
}

#[test]
fn duplicate_keys_last_value_first_position() {
    // json.dumps(json.loads('{"a":1,"b":2,"a":3,"c":4,"b":5}'))
    let v = loads(r#"{"a":1,"b":2,"a":3,"c":4,"b":5}"#).unwrap();
    assert_eq!(
        dumps(&v, &DumpOptions::default()).unwrap(),
        r#"{"a": 3, "b": 5, "c": 4}"#
    );
}

#[test]
fn sort_keys_orders_by_code_point_not_utf16() {
    // sorted(["\U0001f600", "\uffff"]) puts U+FFFF first in Python (code points), UTF-16 order would not
    let v = loads("{\"\u{1F600}\": 1, \"\u{FFFF}\": 2, \"\u{E000}\": 3, \"\\ud800\": 4}").unwrap();
    let s = dumps(
        &v,
        &DumpOptions {
            sort_keys: true,
            ..DumpOptions::default()
        },
    )
    .unwrap();
    assert_eq!(
        s,
        "{\"\\ud800\": 4, \"\\ue000\": 3, \"\\uffff\": 2, \"\\ud83d\\ude00\": 1}"
    );
}

#[test]
fn lone_surrogates_survive_loads_and_dumps() {
    let v = loads(r#""\ud800\u0041""#).unwrap();
    let Value::Str(s) = &v else { panic!() };
    assert!(s.has_surrogate());
    assert_eq!(s.code_points().collect::<Vec<_>>(), vec![0xD800, 0x41]);
    assert_eq!(s.len(), 2);
    assert_eq!(dumps(&v, &DumpOptions::default()).unwrap(), r#""\ud800A""#);
    // ensure_ascii=False writes the surrogate itself: a Rust String cannot hold it
    assert_eq!(
        dumps(&v, &DumpOptions::no_ascii()),
        Err(DumpError::LoneSurrogate)
    );
    // two lone surrogates in a row stay two (Python does not join them), a pair of escapes is one character
    let two = loads(r#""\ud83d\ud83d""#).unwrap();
    assert_eq!(
        dumps(&two, &DumpOptions::default()).unwrap(),
        r#""\ud83d\ud83d""#
    );
    let pair = loads(r#""\ud83d\ude00""#).unwrap();
    let Value::Str(p) = &pair else { panic!() };
    assert_eq!(p.as_str(), Some("\u{1F600}"));
    // a high surrogate then a non-surrogate escape
    let mixed = loads(r#""\ud83d\u0041""#).unwrap();
    assert_eq!(
        dumps(&mixed, &DumpOptions::default()).unwrap(),
        r#""\ud83dA""#
    );
}

#[test]
fn error_messages_as_python() {
    // json.loads(text) in Python 3.12.3: str(JSONDecodeError)
    let cases: &[(&str, &str)] = &[
        (
            r#""\ud800\u0041"#,
            "Invalid \\uXXXX escape: line 1 column 9 (char 8)",
        ),
        (
            r#""\ud83d\ude00"#,
            "Invalid \\uXXXX escape: line 1 column 9 (char 8)",
        ),
        (
            r#""\ud83d\ude0""#,
            "Invalid \\uXXXX escape: line 1 column 9 (char 8)",
        ),
        (
            r#""\ud83d\ude0g""#,
            "Invalid \\uXXXX escape: line 1 column 9 (char 8)",
        ),
        (
            "\"abc",
            "Unterminated string starting at: line 1 column 1 (char 0)",
        ),
        (
            "\"\\",
            "Unterminated string starting at: line 1 column 1 (char 0)",
        ),
        (
            r#""\u0041"#,
            "Invalid \\uXXXX escape: line 1 column 3 (char 2)",
        ),
        ("[1 2]", "Expecting ',' delimiter: line 1 column 4 (char 3)"),
        ("[1", "Expecting ',' delimiter: line 1 column 3 (char 2)"),
        (
            r#"{"a":1 "b":2}"#,
            "Expecting ',' delimiter: line 1 column 8 (char 7)",
        ),
        (r#"{"a" :"#, "Expecting value: line 1 column 7 (char 6)"),
        (r#"{"a":"#, "Expecting value: line 1 column 6 (char 5)"),
        ("[", "Expecting value: line 1 column 2 (char 1)"),
        (
            "{",
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        ("   ", "Expecting value: line 1 column 4 (char 3)"),
        ("1 x", "Extra data: line 1 column 3 (char 2)"),
        ("tru", "Expecting value: line 1 column 1 (char 0)"),
        ("nulL", "Expecting value: line 1 column 1 (char 0)"),
        ("-Infinit", "Expecting value: line 1 column 1 (char 0)"),
        ("NaN1", "Extra data: line 1 column 4 (char 3)"),
        // line and column across newlines and non-ASCII characters (columns count code points)
        (
            "[\n \u{e9}\u{e9}\n 1,\n x]",
            "Expecting value: line 2 column 2 (char 3)",
        ),
        (
            "[1,\n2,\n\u{1F600}]",
            "Expecting value: line 3 column 1 (char 7)",
        ),
    ];
    for &(text, want) in cases {
        assert_eq!(load_err(text), want, "{text:?}");
    }
}

#[test]
fn int_digit_limit_and_depth_limit() {
    // json.loads("1" * 4300) works, 4301 raises ValueError("Exceeds the limit (4300 digits) ...")
    assert!(loads(&"1".repeat(4300)).is_ok());
    let e = loads(&"1".repeat(4301)).unwrap_err();
    assert_eq!(e.kind, LoadErrorKind::IntDigits);
    assert_eq!(
        e.to_string(),
        "Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits; use sys.set_int_max_str_digits() to increase the limit"
    );
    assert_eq!(
        loads(&format!("-{}", "1".repeat(4301))).unwrap_err().kind,
        LoadErrorKind::IntDigits
    );
    // str(int) and json.dumps of such an int refuse as well
    let big = Value::Int(PyInt::from_decimal(&"1".repeat(4301)).unwrap());
    assert_eq!(
        dumps(&big, &DumpOptions::default()),
        Err(DumpError::IntDigits)
    );
    assert_eq!(as_text(&big), Err(DumpError::IntDigits));
    // nesting: 9997 loads in Python 3.12.3 (from a shallow stack), 9998 raises RecursionError
    let nest = |n: usize| format!("{}{}", "[".repeat(n), "]".repeat(n));
    let ok = loads(&nest(pyjson::MAX_DEPTH)).unwrap();
    assert_eq!(
        loads(&nest(pyjson::MAX_DEPTH + 1)).unwrap_err().kind,
        LoadErrorKind::Recursion
    );
    let objs = |n: usize| format!("{}1{}", "{\"a\":".repeat(n), "}".repeat(n));
    assert!(loads(&objs(pyjson::MAX_DEPTH)).is_ok());
    assert_eq!(
        loads(&objs(pyjson::MAX_DEPTH + 1)).unwrap_err().kind,
        LoadErrorKind::Recursion
    );
    // dumps of the deep value does not recurse either
    assert_eq!(
        dumps(&ok, &DumpOptions::default()).unwrap(),
        nest(pyjson::MAX_DEPTH)
    );
}

#[test]
fn big_numbers_and_floats_in_loads() {
    let v = loads("[123456789012345678901234567890, -0, 1e400, -1e400, 1e-400, 1E5, -0.0, 0.1e1]")
        .unwrap();
    // json.dumps of it
    assert_eq!(
        dumps(&v, &DumpOptions::default()).unwrap(),
        "[123456789012345678901234567890, 0, Infinity, -Infinity, 0.0, 100000.0, -0.0, 1.0]"
    );
    let Value::List(items) = &v else { panic!() };
    let Value::Int(n) = &items[0] else { panic!() };
    assert_eq!(n.to_i64(), None);
    assert_eq!(n.to_u64(), None);
    assert_eq!(n.to_string(), "123456789012345678901234567890");
    assert_eq!(
        PyInt::from_decimal("-9223372036854775808")
            .unwrap()
            .to_i64(),
        Some(i64::MIN)
    );
    assert_eq!(
        PyInt::from_decimal("18446744073709551615")
            .unwrap()
            .to_u64(),
        Some(u64::MAX)
    );
    assert_eq!(PyInt::from_decimal("01"), None);
    assert_eq!(PyInt::from_decimal("-"), None);
    assert_eq!(PyInt::from_decimal("-0").unwrap().to_string(), "0");
}

#[test]
fn nan_and_out_of_range_floats() {
    let v = loads("[NaN, Infinity, -Infinity]").unwrap();
    assert_eq!(
        dumps(&v, &DumpOptions::default()).unwrap(),
        "[NaN, Infinity, -Infinity]"
    );
    // json.dumps(v, allow_nan=False): ValueError("Out of range float values are not JSON compliant: nan")
    let strict = DumpOptions {
        allow_nan: false,
        ..DumpOptions::default()
    };
    let err = dumps(&v, &strict).unwrap_err();
    assert!(matches!(err, DumpError::NonFiniteFloat(x) if x.is_nan()));
    assert_eq!(
        err.to_string(),
        "Out of range float values are not JSON compliant: nan"
    );
    for (text, shown) in [("[Infinity]", "inf"), ("[-Infinity]", "-inf")] {
        let e = dumps(&loads(text).unwrap(), &strict).unwrap_err();
        assert_eq!(
            e.to_string(),
            format!("Out of range float values are not JSON compliant: {shown}")
        );
    }
    assert_eq!(dumps(&loads("[1.5]").unwrap(), &strict).unwrap(), "[1.5]");
}

#[test]
fn as_text_of_each_type() {
    let t = |s: &str| as_text(&loads(s).unwrap()).unwrap();
    assert_eq!(t("null"), PyStr::from(""));
    assert_eq!(t("true"), PyStr::from("yes"));
    assert_eq!(t("false"), PyStr::from("no"));
    assert_eq!(
        t("12345678901234567890123"),
        PyStr::from("12345678901234567890123")
    );
    assert_eq!(t("1.5"), PyStr::from("1.5"));
    assert_eq!(t("100000.0"), PyStr::from("100000"));
    assert_eq!(t("\"x\""), PyStr::from("x"));
    assert_eq!(t("[\"\u{e9}\", 1.0]"), PyStr::from("[\"\u{e9}\", 1.0]"));
}
