//! Every case of `tests/vectors/config_cases.json` (recorded from Python's own `load_config`) through the Rust loader.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use ampi_bridge::config::{Config, ConfigError, LoadEnv, load_config};
use ampi_bridge::pathlib::Host;
use base64::Engine;
use pyjson::{Dict, PyStr, Value};

fn vectors() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../tests/vectors")
}

fn load(name: &str) -> Value {
    let text = std::fs::read_to_string(vectors().join(name)).unwrap();
    pyjson::loads(&text).unwrap()
}

fn get<'a>(d: &'a Dict, k: &str) -> Option<&'a Value> {
    d.get(&PyStr::from(k))
}

fn dict(v: &Value) -> &Dict {
    match v {
        Value::Dict(d) => d,
        other => panic!("not an object: {other:?}"),
    }
}

fn text(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        other => panic!("not a string: {other:?}"),
    }
}

fn s(x: &str) -> Value {
    Value::str(x)
}

fn strs(items: &[String]) -> Value {
    Value::List(items.iter().map(|x| s(x)).collect())
}

fn opt(x: Option<&String>) -> Value {
    x.map_or(Value::Null, |v| s(v))
}

fn int(n: u64) -> Value {
    Value::Int(pyjson::PyInt::from_decimal(&n.to_string()).unwrap())
}

fn obj(pairs: Vec<(&str, Value)>) -> Value {
    let mut d = Dict::new();
    for (k, v) in pairs {
        d.insert(PyStr::from(k), v);
    }
    Value::Dict(d)
}

/// The normal form of the generator (`norm` in `gen_config_vectors.py`).
fn norm(c: &Config) -> Value {
    obj(vec![
        ("claude_command", strs(&c.claude_command)),
        ("db_path", s(&c.db_path.to_string_lossy())),
        ("max_concurrent_runs", int(c.max_concurrent_runs)),
        ("run_timeout_seconds", int(c.run_timeout_seconds)),
        (
            "profiles",
            Value::List(
                c.profiles
                    .iter()
                    .map(|p| {
                        obj(vec![
                            ("name", s(&p.name)),
                            ("bot_token_env", s(&p.bot_token_env)),
                            ("bot_token", s(&p.bot_token)),
                            (
                                "owner_ids",
                                Value::List(p.owner_ids.iter().map(|i| Value::int(*i)).collect()),
                            ),
                            ("workspace", s(&p.workspace.to_string_lossy())),
                            ("model", opt(p.model.as_ref())),
                            ("allowed_tools", strs(&p.allowed_tools)),
                            ("extra_args", strs(&p.extra_args)),
                            (
                                "groups",
                                Value::List(
                                    p.groups
                                        .iter()
                                        .map(|g| {
                                            obj(vec![
                                                ("chat_id", Value::int(g.chat_id)),
                                                ("name", s(&g.name)),
                                                ("batch_seconds", Value::Float(g.batch_seconds)),
                                                ("fresh_session", Value::Bool(g.fresh_session)),
                                            ])
                                        })
                                        .collect(),
                                ),
                            ),
                            (
                                "watchers",
                                Value::List(
                                    p.watchers
                                        .iter()
                                        .map(|w| {
                                            obj(vec![
                                                ("name", s(&w.name)),
                                                ("kind", s(&w.kind)),
                                                ("query", s(&w.query)),
                                                ("every_minutes", Value::Float(w.every_minutes)),
                                                ("at", strs(&w.at)),
                                                ("days", strs(&w.days)),
                                                (
                                                    "allowed_tools",
                                                    w.allowed_tools
                                                        .as_ref()
                                                        .map_or(Value::Null, |t| strs(t)),
                                                ),
                                            ])
                                        })
                                        .collect(),
                                ),
                            ),
                            ("timezone", s(&p.timezone)),
                            ("ask_permissions", Value::Bool(p.ask_permissions)),
                            ("owner_chat_id", Value::int(p.owner_chat_id())),
                        ])
                    })
                    .collect(),
            ),
        ),
        (
            "tools",
            obj(vec![
                ("socket", s(&c.tools.socket)),
                ("tg_reader_socket", s(&c.tools.tg_reader_socket)),
                ("approvals", Value::Bool(c.tools.approvals)),
                ("pkg_socket", s(&c.tools.pkg_socket)),
            ]),
        ),
        (
            "claude_settings",
            c.claude_settings
                .as_ref()
                .map_or(Value::Null, |p| s(&p.to_string_lossy())),
        ),
        ("telegram_api", s(&c.telegram_api)),
    ])
}

fn scrub(v: &Value, real: &str) -> Value {
    match v {
        Value::Str(x) => s(&x.to_string_lossy().replace(real, "<dir>")),
        Value::List(l) => Value::List(l.iter().map(|x| scrub(x, real)).collect()),
        Value::Dict(d) => {
            let mut out = Dict::new();
            for (k, x) in d {
                out.insert(k.clone(), scrub(x, real));
            }
            Value::Dict(out)
        }
        other => other.clone(),
    }
}

fn temp_dir() -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-cfg-rs-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(&p).unwrap();
    p.canonicalize().unwrap()
}

fn run_case(c: &Dict) -> Value {
    let root = temp_dir();
    std::fs::create_dir(root.join("home")).unwrap();
    if let Some(Value::List(dirs)) = get(c, "dirs") {
        for d in dirs {
            std::fs::create_dir_all(root.join(text(d))).unwrap();
        }
    }
    if let Some(Value::Dict(files)) = get(c, "files") {
        for (rel, body) in files {
            let p = root.join(rel.to_string_lossy().as_ref());
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            std::fs::write(p, text(body)).unwrap();
        }
    }
    let path = root.join("config.toml");
    if get(c, "config_is_dir").is_some() {
        std::fs::create_dir(&path).unwrap();
    } else if get(c, "no_file").is_some() {
    } else if let Some(b) = get(c, "bytes_b64") {
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(text(b))
            .unwrap();
        std::fs::write(&path, bytes).unwrap();
    } else {
        let body = text(get(c, "toml").unwrap()).replace("{DIR}", &root.to_string_lossy());
        std::fs::write(&path, body).unwrap();
    }
    if let Some(Value::Dict(links)) = get(c, "symlinks") {
        for (rel, target) in links {
            std::os::unix::fs::symlink(text(target), root.join(rel.to_string_lossy().as_ref()))
                .unwrap();
        }
    }
    let arg = get(c, "config_arg").map_or_else(|| path.to_string_lossy().into_owned(), text);
    let vars: HashMap<String, String> = dict(get(c, "env").unwrap())
        .iter()
        .map(|(k, v)| (k.to_string_lossy().into_owned(), text(v)))
        .collect();
    let env = LoadEnv {
        vars,
        host: Host {
            home: Some(root.join("home").to_string_lossy().into_owned()),
            cwd: root.clone(),
            passwd: PathBuf::from("/etc/passwd"),
            uid: 0,
        },
    };
    let out = match load_config(&arg, &env) {
        Ok(cfg) => obj(vec![("ok", norm(&cfg))]),
        Err(ConfigError::Invalid(m)) => obj(vec![("error", s(&m))]),
        Err(ConfigError::Crash(c)) => obj(vec![("crash", s(c.error_type))]),
    };
    let out = scrub(&out, &root.to_string_lossy());
    let _ = std::fs::remove_dir_all(&root);
    out
}

#[test]
fn every_case_of_the_python_loader() {
    let doc = load("config_cases.json");
    let Some(Value::List(cases)) = get(dict(&doc), "cases") else {
        panic!("no cases")
    };
    assert!(cases.len() > 400);
    let mut failures = Vec::new();
    for case in cases {
        let c = dict(case);
        let name = text(get(c, "name").unwrap());
        let python = get(c, "output").unwrap();
        let expected = match get(c, "rust_output") {
            Some(v) => v.clone(),
            None => python.clone(),
        };
        let got = run_case(c);
        if got != expected {
            failures.push(format!(
                "{name}:\n   expected {}\n   got      {}",
                pyjson::dumps(&expected, &pyjson::DumpOptions::default()).unwrap_or_default(),
                pyjson::dumps(&got, &pyjson::DumpOptions::default()).unwrap_or_default()
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} case(s) differ:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

#[test]
fn the_nfkc_netloc_list_is_what_python_computed() {
    let doc = load("config_cases.json");
    let Some(Value::List(list)) = get(dict(&doc), "nfkc_netloc_chars") else {
        panic!("no list")
    };
    let python: Vec<u32> = list
        .iter()
        .map(|v| match v {
            Value::Int(n) => u32::try_from(n.to_i64().unwrap()).unwrap(),
            other => panic!("{other:?}"),
        })
        .collect();
    let rust: Vec<u32> = ampi_bridge::urlcheck::NFKC_NETLOC_CHARS
        .iter()
        .map(|c| u32::from(*c))
        .collect();
    assert_eq!(rust, python);
}

#[test]
fn the_python_cases_exercise_every_kind_of_result() {
    let doc = load("config_cases.json");
    let Some(Value::List(cases)) = get(dict(&doc), "cases") else {
        panic!("no cases")
    };
    let kinds: std::collections::BTreeSet<String> = cases
        .iter()
        .map(|c| {
            dict(get(dict(c), "output").unwrap())
                .keys()
                .next()
                .unwrap()
                .to_string_lossy()
                .into_owned()
        })
        .collect();
    assert_eq!(
        kinds.into_iter().collect::<Vec<_>>(),
        vec!["crash".to_owned(), "error".to_owned(), "ok".to_owned()]
    );
}
