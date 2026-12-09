//! Hostile documents: deep nesting must neither crash the process nor overflow a 2 MB stack, and long lines
//! must stay fast. Each test runs on a thread with the 2 MB stack of a default Rust thread.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::time::{Duration, Instant};

use pytoml::{LoadError, Value, loads};

fn on_small_stack<F: FnOnce() + Send + 'static>(f: F) {
    std::thread::Builder::new()
        .stack_size(2 * 1024 * 1024)
        .spawn(f)
        .unwrap()
        .join()
        .unwrap();
}

fn is_recursion(r: &Result<pytoml::Table, LoadError>) -> bool {
    matches!(r, Err(LoadError::Python { error_type: "RecursionError", message }) if message == "maximum recursion depth exceeded")
}

#[test]
fn deep_arrays_and_inline_tables_are_a_recursion_error() {
    on_small_stack(|| {
        for n in [600, 5_000, 200_000] {
            let r = loads(&format!("x = {}{}", "[".repeat(n), "]".repeat(n)));
            assert!(is_recursion(&r), "arrays {n}");
            let r = loads(&format!("x = {}1{}", "{a=".repeat(n), "}".repeat(n)));
            assert!(is_recursion(&r), "inline tables {n}");
            let r = loads(&format!("x = {}", "[".repeat(n)));
            assert!(is_recursion(&r), "unclosed arrays {n}");
        }
    });
}

#[test]
fn dotted_keys_and_headers_have_no_limit() {
    on_small_stack(|| {
        let n = 100_000;
        let key = vec!["a"; n].join(".");
        for doc in [
            format!("{key} = 1"),
            format!("[{key}]\nx = 1"),
            format!("[[{key}]]"),
        ] {
            let t = loads(&doc).unwrap();
            assert_eq!(t.len(), 1);
            // dropping a table nested 100,000 deep, and converting it, does not recurse
            let json = Value::Table(t).to_json();
            drop(json);
        }
    });
}

#[test]
fn long_lines_are_fast() {
    on_small_stack(|| {
        let big = 1_000_000;
        let docs = [
            format!("x = \"{}\"", "a".repeat(big)),
            format!("x = \"\"\"{}\"\"\"", "\\u00e9".repeat(big / 6)),
            format!("x = '{}'", "a".repeat(big)),
            format!("x = '''{}'''", "a\n".repeat(big / 2)),
            format!("# {}", "a".repeat(big)),
            format!("x = [{}]", "1,".repeat(big / 2)),
            format!("x = [{}]", "[],".repeat(big / 3)),
            format!(
                "x = {{{}}}",
                (0..50_000)
                    .map(|i| format!("k{i}=1"))
                    .collect::<Vec<_>>()
                    .join(",")
            ),
            "a=1\n".repeat(100_000),
            (0..100_000).map(|i| format!("k{i}=1\n")).collect(),
            format!("x = {}", "9".repeat(4300)),
            format!("x = 1.{}", "1".repeat(big)),
            format!("x = {}", "1_".repeat(big / 2) + "1"),
            format!("{}= 1", "a ".repeat(big / 2).replace(' ', ".") + "a"),
            "[a]\nb.c.d.e = 1\n".repeat(2),
            format!("x = \"{}", "a".repeat(big)),
            format!("x = '''{}", "a".repeat(big)),
            format!("x = [{}", "1,".repeat(big / 2)),
        ];
        for doc in &docs {
            let start = Instant::now();
            let _ = loads(doc);
            assert!(
                start.elapsed() < Duration::from_secs(5),
                "slow: {:?}",
                start.elapsed()
            );
        }
    });
}

#[test]
fn a_long_hex_literal_converts_in_reasonable_time() {
    on_small_stack(|| {
        let start = Instant::now();
        let t = loads(&format!("x = 0x{}", "f".repeat(200_000))).unwrap();
        assert!(
            start.elapsed() < Duration::from_secs(10),
            "{:?}",
            start.elapsed()
        );
        let Some(Value::Int(n)) = t.get("x") else {
            panic!()
        };
        assert!(n.digits().len() > 240_000);
    });
}

/// Quadratic conversion took 1.9-3.3 s for these; the Karatsuba one takes tens of ms. Release only, generous limit.
#[cfg(not(debug_assertions))]
#[test]
fn radix_literals_of_256_kb_convert_fast() {
    on_small_stack(|| {
        for prefix in ["0x", "0o", "0b"] {
            let len = if prefix == "0b" { 128_000 } else { 256_000 };
            let digit = if prefix == "0b" { "1" } else { "7" };
            let start = Instant::now();
            loads(&format!("x = {prefix}{}", digit.repeat(len))).unwrap();
            assert!(
                start.elapsed() < Duration::from_millis(1000),
                "{prefix}: {:?}",
                start.elapsed()
            );
        }
    });
}
