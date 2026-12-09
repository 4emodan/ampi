//! Every probe of `tests/vectors/py_regex_probes.json` against `PyRegex`, and every pattern of
//! `py_regex_inventory.json` compiles.

mod common;

use common::{get, int, list, text, vector};
use pyjson::Value;
use pytext::{Flags, PyMatch, PyRegex};

/// `[start, end, groups]` of a match, as the vector has it.
type Shape = Option<(usize, usize, Vec<Option<String>>)>;

fn shape(m: Option<PyMatch<'_>>) -> Shape {
    m.map(|m| {
        let (s, e) = m.span();
        (
            s,
            e,
            m.groups()
                .into_iter()
                .map(|g| g.map(str::to_owned))
                .collect(),
        )
    })
}

fn expected(v: &Value) -> Shape {
    match v {
        Value::Null => None,
        Value::List(items) => {
            let groups = list(&items[2])
                .iter()
                .map(|g| match g {
                    Value::Null => None,
                    other => Some(text(other)),
                })
                .collect();
            Some((int(&items[0]) as usize, int(&items[1]) as usize, groups))
        }
        other => panic!("bad match entry {other:?}"),
    }
}

/// The `$` bug of S5 (`re.match` of `^...$` accepts a trailing `\n`), as (case index, probe index): the name
/// checks `config.py:16` (case 35, `_NAME_RE.match` at config.py:171/196/292) and `permissions.py:43` (case 38,
/// `PACKAGE_RE.match` at permissions.py:210). Python's `.match` accepts these probes; the Rust port must use
/// `fullmatch` for them, which refuses.
const DOLLAR_NEWLINE_BUG: &[(usize, usize)] = &[
    (35, 8),
    (35, 41),
    (35, 52),
    (35, 63),
    (38, 8),
    (38, 41),
    (38, 52),
    (38, 63),
    (38, 75),
];

#[test]
fn every_probe_gives_pythons_result() {
    let doc = vector("py_regex_probes.json");
    let cases = list(get(&doc, "cases"));
    assert_eq!(cases.len(), 52);
    let mut checked = 0;
    for (n, case) in cases.iter().enumerate() {
        let input = get(case, "input");
        let pattern = text(get(input, "pattern"));
        let flags = int(get(input, "flags"));
        let re = PyRegex::from_flag_bits(&pattern, u32::try_from(flags).unwrap_or(0))
            .unwrap_or_else(|e| panic!("case {n} {pattern:?}: {e}"));
        let probes = list(get(input, "probes"));
        let outputs = list(get(case, "output"));
        assert_eq!(probes.len(), outputs.len());
        for (i, (probe, out)) in probes.iter().zip(outputs).enumerate() {
            let probe = text(probe);
            let out = list(out);
            let got = [
                shape(re.match_(&probe).unwrap()),
                shape(re.search(&probe).unwrap()),
                shape(re.fullmatch(&probe).unwrap()),
            ];
            for (k, what) in ["match", "search", "fullmatch"].iter().enumerate() {
                assert_eq!(
                    got[k],
                    expected(&out[k]),
                    "case {n} {pattern:?} flags {flags}: {what} of probe {i} {probe:?}"
                );
                checked += 1;
            }
        }
    }
    assert!(checked > 10_000, "only {checked} results compared");
}

#[test]
fn dollar_before_trailing_newline_is_python_for_match_and_fullmatch_for_name_checks() {
    let doc = vector("py_regex_probes.json");
    let cases = list(get(&doc, "cases"));
    // the listed probes are exactly the ones where Python's match accepts and fullmatch refuses, in the two name checks
    let mut found = Vec::new();
    for n in [35, 38] {
        let case = &cases[n];
        let input = get(case, "input");
        let pattern = text(get(input, "pattern"));
        assert!(
            pattern.starts_with('^') && pattern.ends_with('$'),
            "{pattern}"
        );
        let re = PyRegex::new(&pattern, Flags::NONE).unwrap();
        for (i, (probe, out)) in list(get(input, "probes"))
            .iter()
            .zip(list(get(case, "output")))
            .enumerate()
        {
            let probe = text(probe);
            let py = list(out);
            let (py_match, py_full) = (&py[0], &py[2]);
            if !matches!(py_match, Value::Null) && matches!(py_full, Value::Null) {
                found.push((n, i));
                assert!(probe.ends_with('\n'), "{probe:?}");
                // Python's .match accepts it: PyRegex.match_ reproduces that ...
                assert!(re.match_(&probe).unwrap().is_some(), "match of {probe:?}");
                // ... and the Rust name check, which is fullmatch, refuses it
                assert!(
                    re.fullmatch(&probe).unwrap().is_none(),
                    "fullmatch of {probe:?}"
                );
            }
        }
    }
    assert_eq!(found, DOLLAR_NEWLINE_BUG);
}

#[test]
fn every_inventory_pattern_compiles_or_is_listed() {
    let doc = vector("py_regex_inventory.json");
    let patterns = list(get(&doc, "patterns"));
    assert_eq!(patterns.len(), 79);
    let mut compiled = 0;
    let mut dynamic = 0;
    for p in patterns {
        let flags = match get(p, "flags_value") {
            Value::Int(n) => n.to_u64().unwrap() as u32,
            _ => 0,
        };
        match get(p, "pattern") {
            Value::Str(s) => {
                let src = s.as_str().unwrap();
                let re = PyRegex::from_flag_bits(src, flags).unwrap_or_else(|e| {
                    panic!(
                        "{}:{} {src:?}: {e}",
                        text(get(p, "file")),
                        int(get(p, "line"))
                    )
                });
                // a compiled pattern answers on the empty string and on its own text without an engine error
                re.search("").unwrap();
                re.search(src).unwrap();
                compiled += 1;
            }
            _ => {
                // The two patterns that are not text constants: user data (`ignore` patterns of `web.change`),
                // watch_spec.py:555 (compile check) and triggers.py:179 (`re.I`, search per line). The port
                // compiles the user's text with `PyRegex` at load time, see `user_patterns_*` below.
                dynamic += 1;
            }
        }
    }
    assert_eq!((compiled, dynamic), (77, 2));
}
