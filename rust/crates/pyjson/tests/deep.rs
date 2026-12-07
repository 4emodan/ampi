//! A value nested as deeply as `loads` accepts must be cloned, compared, printed, encoded and dropped on a small
//! stack: Rust's derived `Clone`, `PartialEq` and `Debug` recurse once per level and would abort the process.
#![allow(clippy::unwrap_used, clippy::expect_used)]

use pyjson::{DumpError, DumpOptions, MAX_DEPTH, Value, dumps, loads};

/// Runs `f` on a thread with the 2 MB stack that Rust gives test threads (and spawned threads) by default.
fn on_small_stack(f: impl FnOnce() + Send + 'static) {
    std::thread::Builder::new()
        .stack_size(2 * 1024 * 1024)
        .spawn(f)
        .unwrap()
        .join()
        .unwrap();
}

fn nest_lists(n: usize) -> String {
    format!("{}{}", "[".repeat(n), "]".repeat(n))
}

fn nest_dicts(n: usize) -> String {
    format!("{}1{}", "{\"a\":".repeat(n), "}".repeat(n))
}

#[test]
fn clone_eq_and_debug_at_the_maximum_depth() {
    on_small_stack(|| {
        for text in [nest_lists(MAX_DEPTH), nest_dicts(MAX_DEPTH)] {
            let v = loads(&text).unwrap();
            let copy = v.clone();
            assert!(v == copy);
            // the compact Debug text has one `List([` / `Dict({` per level
            let shown = format!("{v:?}");
            assert!(shown.len() > MAX_DEPTH * 6);
            assert!(
                shown.starts_with("List([List([") || shown.starts_with("Dict({PyStr(a): Dict({")
            );
            // one different leaf deep inside makes them unequal
            let other = loads(&text.replacen('1', "2", 1)).unwrap();
            assert_eq!(v == other, !text.contains('1'));
            drop((v, copy, other));
        }
    });
}

#[test]
fn unequal_deep_values_differ() {
    on_small_stack(|| {
        let a = loads(&nest_dicts(MAX_DEPTH)).unwrap();
        let b = loads(&nest_dicts(MAX_DEPTH).replace("1}", "2}")).unwrap();
        assert!(a != b);
        assert!(a == a.clone());
    });
}

#[test]
fn dumps_without_indent_reaches_the_maximum_depth() {
    on_small_stack(|| {
        let text = nest_lists(MAX_DEPTH);
        let v = loads(&text).unwrap();
        assert_eq!(dumps(&v, &DumpOptions::default()).unwrap(), text);
    });
}

#[test]
fn dumps_with_indent_stops_where_pythons_pure_python_encoder_stops() {
    // Python 3.12: json.dumps(v, indent=1) is fine for 995 nested lists (or dicts) and raises RecursionError for
    // 996, because indent selects the pure-Python encoder
    let indented = DumpOptions {
        indent: Some(1),
        ..DumpOptions::default()
    };
    for mk in [nest_lists, nest_dicts] {
        let ok = loads(&mk(995)).unwrap();
        assert!(dumps(&ok, &indented).is_ok());
        let deep = loads(&mk(996)).unwrap();
        assert_eq!(dumps(&deep, &indented), Err(DumpError::Recursion));
        // the default encoder is not limited this way
        assert!(dumps(&deep, &DumpOptions::default()).is_ok());
    }
}

#[test]
fn debug_text_is_what_derive_debug_printed() {
    let v =
        loads(r#"{"a": [1, -2.5, "x\n", null, true, {}, []], "b": 12345678901234567890}"#).unwrap();
    assert_eq!(
        format!("{v:?}"),
        "Dict({PyStr(a): List([Int(PyInt { negative: false, digits: \"1\" }), Float(-2.5), Str(PyStr(x\\n)), Null, \
         Bool(true), Dict({}), List([])]), PyStr(b): Int(PyInt { negative: false, digits: \"12345678901234567890\" })})"
    );
    assert_eq!(format!("{:?}", Value::List(vec![])), "List([])");
    assert_eq!(format!("{:?}", Value::Null), "Null");
    let small = loads(r#"{"k": [1, null]}"#).unwrap();
    assert_eq!(
        format!("{small:#?}"),
        "Dict(\n    {\n        PyStr(k): List(\n            [\n                Int(\n                    PyInt {\n                        negative: false,\n                        digits: \"1\",\n                    },\n                ),\n                Null,\n            ],\n        ),\n    },\n)"
    );
}
