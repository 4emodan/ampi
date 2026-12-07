//! Shared by the vector tests: reading `tests/vectors/*.json` (with `pyjson::loads`, so the text is exactly what
//! Python wrote), turning a case's files into bytes, and comparing results with Python's by their `json.dumps` text
//! (which catches key order and the difference between `1` and `1.0`).
#![allow(dead_code, clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::path::PathBuf;

use base64::Engine as _;
use pyjson::{DumpOptions, Value, dumps, loads};
use watch_spec::py::{dict_of, get, has};
use watch_spec::{Error, Files, Spec};

/// One file of vectors.
pub struct Vectors {
    pub name: String,
    pub doc: Value,
}

/// One case.
pub struct Case<'a> {
    pub index: usize,
    pub input: &'a Value,
    pub output: Option<&'a Value>,
    pub error: Option<String>,
    pub error_type: Option<String>,
}

pub fn load(name: &str) -> Vectors {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/vectors")
        .join(format!("{name}.json"));
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{}: {e}", path.display()));
    let doc = loads(&text).unwrap_or_else(|e| panic!("{name}: {e}"));
    Vectors {
        name: name.to_owned(),
        doc,
    }
}

fn text_of(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        _ => String::new(),
    }
}

impl Vectors {
    /// A header entry (`contexts` ...).
    pub fn header(&self, key: &str) -> &Value {
        get(dict_of(&self.doc).unwrap(), key)
    }

    pub fn cases(&self) -> Vec<Case<'_>> {
        let Value::List(items) = self.header("cases") else {
            panic!("{}: no cases", self.name);
        };
        items
            .iter()
            .enumerate()
            .map(|(index, c)| {
                let d = dict_of(c).unwrap();
                let error = has(d, "error").then(|| text_of(get(d, "error")));
                let error_type = has(d, "error_type").then(|| text_of(get(d, "error_type")));
                Case {
                    index,
                    input: get(d, "input"),
                    output: has(d, "output").then(|| get(d, "output")),
                    error,
                    error_type,
                }
            })
            .collect()
    }
}

/// `json.dumps(v)` of a value, for comparing.
pub fn show(v: &Value) -> String {
    dumps(v, &DumpOptions::default()).unwrap_or_else(|e| format!("<{e}>"))
}

/// The bytes a case's file value stands for (`dec_files`): text, `{"b64"}` or `{"fill","n"}`; `None` for a value
/// that is not bytes (a number, null, a list).
pub fn bytes_of(v: &Value) -> Option<Vec<u8>> {
    match v {
        Value::Str(s) => Some(s.to_string_lossy().as_bytes().to_vec()),
        Value::Dict(d) if has(d, "b64") => {
            let b = text_of(get(d, "b64"));
            Some(base64::engine::general_purpose::STANDARD.decode(b).unwrap())
        }
        Value::Dict(d) if has(d, "fill") => {
            let unit = text_of(get(d, "fill"));
            let Value::Int(n) = get(d, "n") else {
                panic!("fill without n")
            };
            let n = usize::try_from(n.to_u64().unwrap()).unwrap();
            Some(unit.repeat(n).into_bytes())
        }
        _ => None,
    }
}

/// `dec_files` of a case: path and bytes (`None` for a value that is not bytes), in the case's order.
pub fn entries_of(files: &Value) -> Vec<(String, Option<Vec<u8>>)> {
    // Anything that is not a dict stands for an empty snapshot (Python refuses both the same way).
    let Some(d) = dict_of(files) else {
        return Vec::new();
    };
    d.iter()
        .map(|(k, v)| (k.to_string_lossy().into_owned(), bytes_of(v)))
        .collect()
}

/// The snapshot of a case whose files are all bytes.
pub fn files_of(files: &Value) -> Files {
    entries_of(files)
        .into_iter()
        .map(|(p, d)| (p, d.expect("a file that is not bytes")))
        .collect()
}

/// The older files (`spec_starter`, `snapshot_hash`): every file is base64 of its bytes.
pub fn files_b64(files: &Value) -> Files {
    dict_of(files)
        .unwrap()
        .iter()
        .map(|(k, v)| {
            let bytes = base64::engine::general_purpose::STANDARD
                .decode(text_of(v))
                .unwrap();
            (k.to_string_lossy().into_owned(), bytes)
        })
        .collect()
}

/// `{name, description, triggers, steps, limits, uses, hash, social, trigger_identities}` as `watch_spec_parse` stores it.
pub fn spec_result(spec: &Spec) -> Result<Value, Error> {
    use watch_spec::py::{obj, str_list};
    let limits = Value::Dict(
        spec.limits
            .pairs()
            .into_iter()
            .map(|(k, v)| (pyjson::PyStr::from(k), Value::int(v)))
            .collect(),
    );
    let mut ids = Vec::new();
    for t in &spec.triggers {
        ids.push(Value::str(&watch_spec::trigger_identity(t)?));
    }
    Ok(obj(vec![
        ("name", Value::str(&spec.name)),
        ("description", Value::str(&spec.description)),
        ("triggers", Value::List(spec.triggers.clone())),
        ("steps", Value::List(spec.steps.clone())),
        ("limits", limits),
        ("uses", str_list(spec.uses.iter().map(String::as_str))),
        ("hash", Value::str(&spec.hash)),
        ("social", Value::Bool(spec.social())),
        ("trigger_identities", Value::List(ids)),
    ]))
}

/// Counts the cases of one file and collects what differs.
pub struct Tally {
    name: String,
    pub passed: usize,
    /// Cases where Python's error is `tomllib`'s wording and Rust refuses the document with the `toml` crate's.
    pub toml_wording: Vec<usize>,
    wording_pairs: Vec<String>,
    failures: Vec<String>,
}

impl Tally {
    pub fn new(name: &str) -> Self {
        Self {
            name: name.to_owned(),
            passed: 0,
            toml_wording: Vec::new(),
            wording_pairs: Vec::new(),
            failures: Vec::new(),
        }
    }

    fn fail(&mut self, case: &Case<'_>, why: String) {
        let mut shown = show(case.input);
        shown.truncate(
            shown
                .char_indices()
                .nth(400)
                .map_or(shown.len(), |(i, _)| i),
        );
        self.failures
            .push(format!("#{} {why}\n    input: {shown}", case.index));
    }

    /// Compares one result with the case: an output (by its JSON text), a refusal (exact text), or a Python crash
    /// (class and text).
    pub fn record(&mut self, case: &Case<'_>, got: Result<Value, Error>) {
        match (&case.output, &case.error, got) {
            (Some(want), _, Ok(v)) => {
                let (a, b) = (show(&v), show(want));
                if a == b {
                    self.passed += 1;
                } else {
                    self.fail(
                        case,
                        format!(
                            "output differs\n    want: {}\n    got:  {}",
                            clip(&b),
                            clip(&a)
                        ),
                    );
                }
            }
            (Some(want), _, Err(e)) => {
                self.fail(
                    case,
                    format!(
                        "want output {} but got error {}: {}",
                        clip(&show(want)),
                        e.error_type().unwrap_or("SpecError"),
                        clip(e.message())
                    ),
                );
            }
            (None, Some(want), Ok(v)) => {
                self.fail(
                    case,
                    format!("want error {want:?} but got output {}", clip(&show(&v))),
                );
            }
            (None, Some(want), Err(Error::Toml(m))) => {
                if m == *want {
                    // the same words (a byte order mark)
                    self.passed += 1;
                } else if case.error_type.is_none()
                    && want.starts_with("watcher.toml: ")
                    && m.starts_with("watcher.toml: ")
                {
                    self.toml_wording.push(case.index);
                    self.wording_pairs.push(format!(
                        "#{}: python {want:?}\n        rust   {m:?}",
                        case.index
                    ));
                } else {
                    self.fail(
                        case,
                        format!("want error {want:?} but got a TOML error {m:?}"),
                    );
                }
            }
            (None, Some(want), Err(e)) => {
                let same_type = e.error_type().map(str::to_owned) == case.error_type;
                if same_type && e.message() == want {
                    self.passed += 1;
                } else {
                    self.fail(
                        case,
                        format!(
                            "error differs\n    want: {} {:?}\n    got:  {} {:?}",
                            case.error_type.as_deref().unwrap_or("SpecError"),
                            clip(want),
                            e.error_type().unwrap_or("SpecError"),
                            clip(e.message())
                        ),
                    );
                }
            }
            (None, None, _) => panic!("case without output or error"),
        }
    }

    /// Prints the count and fails the test if any case differs.
    pub fn finish(self, total: usize) {
        eprintln!(
            "{}: {} of {total} cases match exactly; {} differ only in tomllib's wording of a TOML error; {} fail",
            self.name,
            self.passed,
            self.toml_wording.len(),
            self.failures.len()
        );
        if !self.toml_wording.is_empty() {
            eprintln!(
                "{}: tomllib-worded cases:\n{}",
                self.name,
                self.wording_pairs.join("\n")
            );
        }
        assert!(
            self.failures.is_empty(),
            "{} cases fail in {}:\n{}",
            self.failures.len(),
            self.name,
            self.failures
                .iter()
                .take(12)
                .cloned()
                .collect::<Vec<_>>()
                .join("\n")
        );
        assert_eq!(self.passed + self.toml_wording.len(), total);
    }
}

fn clip(s: &str) -> String {
    match s.char_indices().nth(500) {
        Some((i, _)) => format!("{}...", &s[..i]),
        None => s.to_owned(),
    }
}
