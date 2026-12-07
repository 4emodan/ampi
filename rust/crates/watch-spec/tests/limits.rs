//! Where Python's limits and quirks bite: values nested as deep as `json.loads` allows, on a 2 MB stack (the
//! default of a thread); `render`'s recursion limit counted in Python frames; long error texts; date and time
//! values compared as Python compares them; `risk` and `condition` on hand-built input.
//!
//! The thresholds were measured on Python 3.12.3 (`ws.render(...)` called three frames down from module level, so
//! `caller_frames` is 3 below; 4 for the helper that wraps the call in one more function).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use pyjson::{Dict, Foreign, Value, loads};
use watch_spec::py::{self, obj};
use watch_spec::retry::{Retry, failure, retry_decision};
use watch_spec::template::{has_template_at, refs_in_at, render_at};
use watch_spec::{Error, check_output, condition, risk, route_allowed, trigger_identity};

/// Runs `f` on a thread with the default 2 MB stack of a Rust thread.
fn small_stack<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> T {
    std::thread::Builder::new()
        .stack_size(2 << 20)
        .spawn(f)
        .unwrap()
        .join()
        .unwrap_or_else(|_| panic!("the thread died (a stack overflow aborts the process instead)"))
}

fn nest(n: usize, leaf: Value) -> Value {
    let mut v = leaf;
    for _ in 0..n {
        v = Value::List(vec![v]);
    }
    v
}

fn nest_dict(n: usize, leaf: Value) -> Value {
    let mut v = leaf;
    for _ in 0..n {
        let mut d = Dict::new();
        d.insert(py::key("k"), v);
        v = Value::Dict(d);
    }
    v
}

fn when(path: &str, form: &str, value: Value) -> Value {
    obj(vec![("path", Value::str(path)), (form, value)])
}

fn ctx(v: Value) -> Value {
    obj(vec![("item", obj(vec![("v", v)]))])
}

fn kind(e: &Error) -> String {
    format!("{}: {}", e.error_type().unwrap_or("SpecError"), e.message())
}

fn is_recursion(r: &Result<Value, Error>) -> bool {
    matches!(r, Err(e) if e.error_type() == Some("RecursionError"))
}

/// The most levels `f` accepts (it errors with a `RecursionError` above), by bisection.
fn max_depth(mut f: impl FnMut(usize) -> bool) -> usize {
    let (mut lo, mut hi) = (0usize, 1200usize);
    while lo < hi {
        let mid = (lo + hi).div_ceil(2);
        if f(mid) {
            lo = mid;
        } else {
            hi = mid - 1;
        }
    }
    lo
}

const DEEP: usize = 9997;

#[test]
fn deep_values_do_not_overflow_a_2mb_stack() {
    small_stack(|| {
        let deep = nest(DEEP, Value::int(1));
        let ctx_v = ctx(nest(DEEP, Value::int(1)));
        for form in ["equals", "in", "not_in"] {
            let given = if form == "equals" {
                nest(DEEP, Value::int(1))
            } else {
                Value::List(vec![nest(DEEP, Value::int(1))])
            };
            let got = condition(&when("item.v", form, given), &ctx_v).unwrap();
            assert_eq!(got, form != "not_in", "{form}");
        }
        let other = nest(DEEP, Value::int(2));
        assert!(!py::eq(&deep, &other));
        assert!(py::eq(&deep, &deep.clone()));
        assert_eq!(py::repr_value(&deep).len(), 2 * DEEP + 1);
        let dicts = nest_dict(DEEP, Value::Null);
        assert!(py::eq(&dicts, &dicts.clone()));
        assert!(py::repr_value(&dicts).starts_with("{'k': {'k': "));

        // `route_allowed`: an allowlist holding the value, and the value itself
        // (a fixed value is compared with `==`; a list is an allowlist, so a deep list is granted by a list of it)
        let mut granted = Dict::new();
        granted.insert(py::key("to"), nest_dict(DEEP, Value::int(1)));
        let mut actual = Dict::new();
        actual.insert(py::key("to"), nest_dict(DEEP, Value::int(1)));
        assert!(route_allowed(&granted, &actual));
        actual.insert(py::key("to"), nest(DEEP, Value::int(1)));
        granted.insert(py::key("to"), Value::List(vec![nest(DEEP, Value::int(1))]));
        assert!(route_allowed(&granted, &actual));
        granted.insert(py::key("to"), Value::List(vec![nest(DEEP, Value::int(2))]));
        assert!(!route_allowed(&granted, &actual));

        // `check_output` of an enum
        let schema = obj(vec![(
            "e",
            obj(vec![
                ("type", Value::str("enum")),
                ("values", Value::List(vec![nest(DEEP, Value::int(1))])),
                ("optional", Value::Bool(false)),
            ]),
        )]);
        let data = obj(vec![("e", nest(DEEP, Value::int(1)))]);
        assert!(check_output(&schema, &data).is_ok());

        // `trigger_identity` hashes the JSON of the value (one level of dict around it)
        let t = obj(vec![
            ("type", Value::str("gmail.new")),
            ("query", nest(DEEP - 3, Value::Null)),
        ]);
        assert_eq!(trigger_identity(&t).unwrap().len(), 16);

        // a deep value inside a route of `risk` and in the manifest text
        let entry = obj(vec![
            ("kind", Value::str("action")),
            ("step", Value::str("s")),
            ("op", Value::str("telegram.send")),
            ("write", Value::Bool(true)),
            ("route", obj(vec![("chat", nest(DEEP - 3, Value::Null))])),
            ("subject", obj(vec![])),
        ]);
        assert!(risk(std::slice::from_ref(&entry)).is_ok());

        // `render` of a reference to a deep value inside text: the recursion limit counts Python frames, and
        // `json.dumps` is not one of them
        let text = render_at(&Value::str("x {{item.v}}"), &ctx_v, 1).unwrap();
        let Value::Str(joined) = &text else {
            panic!("not text")
        };
        assert_eq!(joined.to_string_lossy().len(), 2 + 2 * DEEP + 1);
        // dropping the values must not overflow either (this ends the closure)
        drop((deep, dicts, text));
    });
}

#[test]
fn render_whole_reference_to_deep_value_is_a_recursion_error() {
    // `copy.deepcopy` takes two frames per level: 497 levels from three frames down (Python 3.12.3)
    let wanted = |v: Value| {
        move |n: usize| {
            !is_recursion(&render_at(
                &Value::str("{{item.v}}"),
                &ctx(nest(n, v.clone())),
                3,
            ))
        }
    };
    assert_eq!(max_depth(wanted(Value::str("x"))), 497);
    let dict_wanted = |n: usize| {
        !is_recursion(&render_at(
            &Value::str("{{item.v}}"),
            &ctx(nest_dict(n, Value::str("x"))),
            3,
        ))
    };
    assert_eq!(max_depth(dict_wanted), 497);
    small_stack(|| {
        let r = render_at(
            &Value::str("{{item.v}}"),
            &ctx(nest(DEEP, Value::int(1))),
            1,
        );
        assert!(is_recursion(&r));
    });
}

fn datetime(iso: &str) -> Value {
    Value::Foreign(Foreign {
        type_name: "datetime",
        text: iso.to_owned(),
        repr: String::new(),
    })
}

#[test]
fn render_levels_as_python_counts_frames() {
    let ctx_none = obj(vec![]);
    let by = |name: &str, caller: usize, want: usize, f: &dyn Fn(usize) -> bool| {
        assert_eq!(max_depth(f), want, "{name} (caller {caller})");
    };
    // values: the nesting of the value itself
    by("render list", 3, 996, &|n| {
        render_at(&nest(n, Value::str("x")), &ctx_none, 3).is_ok()
    });
    by("render dict", 3, 996, &|n| {
        render_at(&nest_dict(n, Value::str("x")), &ctx_none, 3).is_ok()
    });
    by("refs_in", 3, 996, &|n| {
        refs_in_at(&nest(n, Value::str("x")), 3).is_ok()
    });
    by("has_template", 3, 995, &|n| {
        has_template_at(&nest(n, Value::str("x")), 3).is_ok()
    });
    // a whole reference: the frames of the copy of what it finds
    let whole = |found: Value| {
        move |n: usize| {
            render_at(&nest(n, Value::str("{{item.v}}")), &ctx(found.clone()), 3).is_ok()
        }
    };
    by("whole scalar", 3, 994, &whole(Value::int(1)));
    by(
        "whole list",
        3,
        992,
        &whole(Value::List(vec![Value::int(1)])),
    );
    by("whole empty list", 3, 994, &whole(Value::List(vec![])));
    by("whole empty dict", 3, 994, &whole(Value::Dict(Dict::new())));
    by(
        "whole dict",
        3,
        992,
        &whole(obj(vec![("a", Value::int(1))])),
    );
    by(
        "whole date",
        3,
        991,
        &whole(Value::Foreign(Foreign {
            type_name: "date",
            text: "1979-05-27".into(),
            repr: String::new(),
        })),
    );
    by(
        "whole naive datetime",
        3,
        991,
        &whole(datetime("1979-05-27T07:32:00")),
    );
    by(
        "whole aware datetime",
        3,
        985,
        &whole(datetime("1979-05-27T07:32:00+00:00")),
    );
    // a reference inside text, one function deeper (the wrapper of the measurement)
    let inside = |found: Value| {
        move |n: usize| {
            let r = render_at(&nest(n, Value::str("a {{item.v}}")), &ctx(found.clone()), 4);
            // a date in text is a `TypeError` (not JSON) once the frames allow it to get that far
            !matches!(&r, Err(e) if e.error_type() == Some("RecursionError"))
        }
    };
    by("text scalar", 4, 993, &inside(Value::int(1)));
    by(
        "text list",
        4,
        990,
        &inside(Value::List(vec![Value::int(1)])),
    );
    by(
        "text dict",
        4,
        990,
        &inside(obj(vec![("a", Value::int(1))])),
    );
    by(
        "text datetime",
        4,
        989,
        &inside(datetime("1979-05-27T07:32:00")),
    );
    // from module level there are two frames more
    assert!(render_at(&nest(998, Value::str("x")), &ctx_none, 1).is_ok());
    assert!(render_at(&nest(999, Value::str("x")), &ctx_none, 1).is_err());
}

#[test]
fn a_megabyte_of_error_text() {
    let long = "x".repeat(1_000_000);
    let http = "HTTP ".repeat(200_000);
    // (text, `_failure(text).transient`, what the engine decides of the run). A megabyte takes seconds in a debug
    // build, so only the cases that tell the paths apart are here.
    let cases = [
        (format!("step a: {long}"), false, Retry::NotEligible),
        (format!("step a: HTTP 503 {long}"), true, Retry::After(60)),
        (
            format!("step a: the AI call failed: {http}"),
            true,
            Retry::NotEligible,
        ),
    ];
    for (text, transient, retry) in &cases {
        let f = failure(text).unwrap();
        assert_eq!(f.transient, *transient, "{}", &text[..40.min(text.len())]);
        assert_eq!(
            retry_decision("failed", true, 0, Some(text), 0).unwrap(),
            *retry,
            "{}",
            &text[..40.min(text.len())]
        );
    }
}

/// `a == b` of dates and datetimes (`tests/cases/datetime_eq.json`, written by `gen_python_datetime_eq.py`).
#[test]
fn dates_and_datetimes_compare_as_python_does() {
    let path =
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/cases/datetime_eq.json");
    let doc = loads(&std::fs::read_to_string(path).unwrap()).unwrap();
    let Value::List(rows) = &doc else {
        panic!("not a list")
    };
    let make = |ty: &Value, iso: &Value| {
        let (Value::Str(ty), Value::Str(iso)) = (ty, iso) else {
            panic!("bad row")
        };
        let type_name = match &*ty.to_string_lossy() {
            "datetime" => "datetime",
            "date" => "date",
            "time" => "time",
            other => panic!("{other}"),
        };
        Value::Foreign(Foreign {
            type_name,
            text: iso.to_string_lossy().into_owned(),
            repr: String::new(),
        })
    };
    let mut n = 0;
    for row in rows {
        let Value::List(r) = row else {
            panic!("bad row")
        };
        let (a, b) = (make(&r[0], &r[1]), make(&r[2], &r[3]));
        let Value::Bool(want) = r[4] else {
            panic!("bad row")
        };
        assert_eq!(py::eq(&a, &b), want, "{row:?}");
        assert_eq!(py::eq(&b, &a), want, "{row:?} (swapped)");
        let got = condition(&when("item.v", "equals", b.clone()), &ctx(a.clone())).unwrap();
        assert_eq!(got, want, "condition {row:?}");
        n += 1;
    }
    assert!(n > 90);
}

#[test]
fn condition_in_with_a_string_or_a_table() {
    let c = |container: Value, v: Value, form: &str| {
        condition(&when("item.v", form, container), &ctx(v))
    };
    let s = |t: &str| Value::str(t);
    assert!(c(s("abc"), s("b"), "in").unwrap());
    assert!(c(s("abc"), s("bc"), "in").unwrap());
    assert!(c(s("abc"), s(""), "in").unwrap());
    assert!(!c(s("abc"), s("d"), "in").unwrap());
    assert!(!c(s("abc"), s("b"), "not_in").unwrap());
    assert_eq!(
        kind(&c(s("abc"), Value::List(vec![s("a")]), "in").unwrap_err()),
        "TypeError: 'in <string>' requires string as left operand, not list"
    );
    assert_eq!(
        kind(&c(s("abc"), Value::Null, "in").unwrap_err()),
        "TypeError: 'in <string>' requires string as left operand, not NoneType"
    );
    let table = obj(vec![("a", Value::int(1))]);
    assert!(c(table.clone(), s("a"), "in").unwrap());
    assert!(!c(table.clone(), s("b"), "in").unwrap());
    assert!(!c(table.clone(), Value::int(1), "in").unwrap());
    assert!(c(table.clone(), s("b"), "not_in").unwrap());
    assert_eq!(
        kind(&c(table.clone(), Value::List(vec![s("a")]), "in").unwrap_err()),
        "TypeError: unhashable type: 'list'"
    );
    assert_eq!(
        kind(&c(table, obj(vec![]), "not_in").unwrap_err()),
        "TypeError: unhashable type: 'dict'"
    );
    assert_eq!(
        kind(&c(Value::int(5), s("a"), "in").unwrap_err()),
        "TypeError: argument of type 'int' is not iterable"
    );
    assert_eq!(
        kind(&c(Value::Null, s("a"), "in").unwrap_err()),
        "TypeError: argument of type 'NoneType' is not iterable"
    );
}

fn llm(tools: Value) -> Value {
    obj(vec![
        ("kind", Value::str("llm")),
        ("step", Value::str("a")),
        ("mode", Value::str("agent")),
        ("model", Value::str("m")),
        ("tools", tools),
    ])
}

fn action(op: Value, route: Value) -> Value {
    obj(vec![
        ("kind", Value::str("action")),
        ("step", Value::str("s")),
        ("op", op),
        ("write", Value::Bool(true)),
        ("route", route),
        ("subject", obj(vec![])),
    ])
}

fn risk_text(entries: &[Value]) -> String {
    match risk(entries) {
        Ok((level, reasons)) => format!("{level} {reasons:?}"),
        Err(e) => kind(&e),
    }
}

/// Every expected text here was produced by Python 3.12.3 (`risk` of the same entry).
#[test]
fn risk_of_hand_built_entries() {
    let t = |tools: Value| risk_text(&[llm(tools)]);
    // `for t in tools` walks a str by characters and a dict by keys
    assert_eq!(
        t(Value::str("Edit")),
        "medium [\"step a: an AI agent (read-only tools)\"]"
    );
    assert_eq!(
        t(Value::str("BashX")),
        "medium [\"step a: an AI agent (read-only tools)\"]"
    );
    assert_eq!(
        t(obj(vec![("Edit", Value::int(1))])),
        "high [\"step a: an AI agent with tools that act (Edit)\"]"
    );
    assert_eq!(
        t(Value::Null),
        "TypeError: 'NoneType' object is not iterable"
    );
    assert_eq!(t(Value::int(3)), "TypeError: 'int' object is not iterable");
    assert_eq!(
        t(Value::List(vec![Value::str("Read"), Value::int(1)])),
        "TypeError: expected string or bytes-like object, got 'int'"
    );
    // the operation
    let route = || obj(vec![]);
    assert_eq!(
        risk_text(&[action(Value::List(vec![Value::str("gmail.send")]), route())]),
        "TypeError: unhashable type: 'list'"
    );
    assert_eq!(
        risk_text(&[action(obj(vec![]), route())]),
        "TypeError: unhashable type: 'dict'"
    );
    assert_eq!(risk_text(&[action(Value::int(5), route())]), "KeyError: 5");
    assert_eq!(risk_text(&[action(Value::Null, route())]), "KeyError: None");
    assert_eq!(
        risk_text(&[action(Value::str("gmail.show"), route())]),
        "KeyError: 'gmail.show'"
    );
    // the route, and what is not an entry
    let op = || Value::str("gmail.send");
    assert_eq!(
        risk_text(&[action(op(), Value::List(vec![Value::int(1)]))]),
        "AttributeError: 'list' object has no attribute 'items'"
    );
    assert_eq!(
        risk_text(&[action(op(), Value::str("x"))]),
        "AttributeError: 'str' object has no attribute 'items'"
    );
    assert_eq!(
        risk_text(&[action(op(), Value::Null)]),
        "AttributeError: 'NoneType' object has no attribute 'items'"
    );
    assert_eq!(
        risk_text(&[Value::int(1)]),
        "TypeError: 'int' object is not subscriptable"
    );
    assert_eq!(
        risk_text(&[Value::str("x")]),
        "TypeError: string indices must be integers, not 'str'"
    );
    assert_eq!(
        risk_text(&[Value::Null]),
        "TypeError: 'NoneType' object is not subscriptable"
    );
    assert_eq!(
        risk_text(&[Value::List(vec![])]),
        "TypeError: list indices must be integers or slices, not str"
    );
    // `trigger_identity` and `condition` say the same of what is not a table
    assert_eq!(
        kind(&trigger_identity(&Value::List(vec![])).unwrap_err()),
        "TypeError: list indices must be integers or slices, not str"
    );
    assert_eq!(
        kind(&trigger_identity(&Value::str("x")).unwrap_err()),
        "TypeError: string indices must be integers, not 'str'"
    );
    assert_eq!(
        kind(&condition(&Value::str("x"), &obj(vec![])).unwrap_err()),
        "TypeError: string indices must be integers, not 'str'"
    );
    assert_eq!(
        kind(&condition(&Value::int(1), &obj(vec![])).unwrap_err()),
        "TypeError: 'int' object is not subscriptable"
    );
}
