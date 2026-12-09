//! The small validators of `watch_spec.py` (`_str`, `_num`, `_bool`, `_str_list`, `_only`), `check_path`,
//! `check_snapshot`, `snapshot_hash` and `text_of` (lines 232-313).

use indexmap::IndexMap;
use pyjson::{Dict, PyStr, Value, float};
use sha2::{Digest, Sha256};

use crate::consts::{HIDDEN_RE, MAX_FILE, MAX_FILES, MAX_SNAPSHOT, PATH_RE, SNAPSHOT_DIRS};
use crate::error::{Error, Result};
use crate::py::{repr, repr_str, repr_value, searchable};

/// A snapshot: relative path to the file's bytes, in the order given (the order decides which problem is named
/// first). Paths are text, so a path with a lone surrogate (which `snapshot_hash` cannot encode in Python
/// either) cannot be built.
pub type Files = IndexMap<String, Vec<u8>>;

/// `_str(v, where, limit, required=True, multiline)` (`:235`).
///
/// # Errors
/// The `SpecError` text of Python.
pub fn text(v: &Value, where_: &str, limit: usize, multiline: bool) -> Result<PyStr> {
    let Value::Str(s) = v else {
        return Err(not_text(where_, limit));
    };
    let hay = searchable(s);
    if pytext::strs::strip(&hay).is_empty() || s.len() > limit {
        return Err(not_text(where_, limit));
    }
    if HIDDEN_RE.is_search(&hay)? || (!multiline && (hay.contains('\n') || hay.contains('\r'))) {
        return Err(Error::spec(format!(
            "{where_}: no line breaks or invisible characters"
        )));
    }
    Ok(crate::py::strip(s))
}

fn not_text(where_: &str, limit: usize) -> Error {
    Error::spec(format!(
        "{where_}: must be text of at most {limit} characters"
    ))
}

/// `_num(v, where, lo, hi)` (`:245`): a number (not a bool) between `lo` and `hi`, as a float.
///
/// # Errors
/// `{where}: must be a number between {lo:g} and {hi:g}`.
pub fn num(v: &Value, where_: &str, lo: f64, hi: f64) -> Result<f64> {
    let bad = || {
        Error::spec(format!(
            "{where_}: must be a number between {} and {}",
            float::format_g(lo),
            float::format_g(hi)
        ))
    };
    let f = match v {
        Value::Int(n) => n.to_f64().ok_or_else(bad)?,
        Value::Float(f) => *f,
        _ => return Err(bad()),
    };
    if lo <= f && f <= hi {
        Ok(f)
    } else {
        Err(bad())
    }
}

/// `_bool(v, where)` (`:251`).
///
/// # Errors
/// `{where}: must be true or false`.
pub fn boolean(v: &Value, where_: &str) -> Result<bool> {
    match v {
        Value::Bool(b) => Ok(*b),
        _ => Err(Error::spec(format!("{where_}: must be true or false"))),
    }
}

/// `_str_list(v, where, limit, count)` (`:257`): one text becomes a list of one; every item is stripped.
///
/// # Errors
/// The `SpecError` text of Python.
pub fn str_list(v: &Value, where_: &str, limit: usize, count: usize) -> Result<Vec<PyStr>> {
    let items: &[Value] = match v {
        Value::Str(_) => std::slice::from_ref(v),
        Value::List(l) => l,
        _ => return Err(not_list(where_, count)),
    };
    let fits = |x: &Value| matches!(x, Value::Str(s) if (1..=limit).contains(&s.len()));
    if items.len() > count || !items.iter().all(fits) {
        return Err(not_list(where_, count));
    }
    let mut out = Vec::with_capacity(items.len());
    for x in items {
        if let Value::Str(s) = x {
            let hay = searchable(s);
            if HIDDEN_RE.is_search(&hay)? || hay.contains('\n') || hay.contains('\r') {
                return Err(Error::spec(format!(
                    "{where_}: no line breaks or invisible characters"
                )));
            }
        }
    }
    for x in items {
        if let Value::Str(s) = x {
            out.push(crate::py::strip(s));
        }
    }
    Ok(out)
}

fn not_list(where_: &str, count: usize) -> Error {
    Error::spec(format!("{where_}: must be a list of at most {count} texts"))
}

/// `_only(d, allowed, where)` (`:267`): no key outside `allowed`; the extra ones are named in code point order.
///
/// # Errors
/// `{where}: unknown field(s) a, b`.
pub fn only(d: &Dict, allowed: &[&str], where_: &str) -> Result<()> {
    let mut extra: Vec<&PyStr> = d
        .keys()
        .filter(|k| !allowed.iter().any(|a| k.as_wtf8() == a.as_bytes()))
        .collect();
    if extra.is_empty() {
        return Ok(());
    }
    extra.sort();
    let names: Vec<String> = extra
        .iter()
        .map(|k| k.to_string_lossy().into_owned())
        .collect();
    Err(Error::spec(format!(
        "{where_}: unknown field(s) {}",
        names.join(", ")
    )))
}

/// `check_path(p)` (`:273`) for a str: a snapshot or space file name, relative, plain characters, no `..`.
///
/// # Errors
/// `bad file name 'p' (letters, digits, . _ - and up to 3 folders; no ..)`.
pub fn check_path_py(p: &PyStr) -> Result<()> {
    let hay = searchable(p);
    if !PATH_RE.is_full(&hay)? || hay.split('/').any(|seg| seg == "..") {
        return Err(bad_path(&repr_str(p)));
    }
    Ok(())
}

/// [`check_path_py`] of a `&str`.
///
/// # Errors
/// See [`check_path_py`].
pub fn check_path(p: &str) -> Result<()> {
    check_path_py(&PyStr::from(p))
}

/// `check_path(p)` of any value (a number, `None`, a list ... is refused with its `repr` in the text).
///
/// # Errors
/// See [`check_path_py`].
pub fn check_path_value(p: &Value) -> Result<()> {
    match p {
        Value::Str(s) => check_path_py(s),
        other => Err(bad_path(&repr_value(other))),
    }
}

fn bad_path(shown: &str) -> Error {
    Error::spec(format!(
        "bad file name {shown} (letters, digits, . _ - and up to 3 folders; no ..)"
    ))
}

/// `check_snapshot(files)` (`:282`) on entries in dict order; `None` is a value that is not `bytes` (Python's
/// `isinstance(data, bytes)` is false). An empty list stands for anything that is not a dict.
///
/// # Errors
/// The `SpecError` text of Python.
pub fn check_snapshot_entries(entries: &[(&str, Option<&[u8]>)]) -> Result<()> {
    if !entries.iter().any(|(p, _)| *p == "watcher.toml") {
        return Err(Error::spec("the snapshot needs watcher.toml"));
    }
    if entries.len() > MAX_FILES {
        return Err(Error::spec(format!(
            "at most {MAX_FILES} files per watcher"
        )));
    }
    let mut total = 0usize;
    for (path, data) in entries {
        check_path(path)?;
        let first = path.split('/').next().unwrap_or("");
        if *path != "watcher.toml" && !SNAPSHOT_DIRS.contains(&first) {
            return Err(Error::spec(format!(
                "{path}: files go in {}/",
                SNAPSHOT_DIRS.join(", ")
            )));
        }
        let Some(data) = data.filter(|d| d.len() <= MAX_FILE) else {
            return Err(Error::spec(format!(
                "{path}: at most {} KB",
                MAX_FILE / 1024
            )));
        };
        if std::str::from_utf8(data).is_err() {
            return Err(Error::spec(format!("{path}: must be UTF-8 text")));
        }
        total += data.len();
    }
    if total > MAX_SNAPSHOT {
        return Err(Error::spec(format!(
            "the watcher's files are larger than {} MB",
            MAX_SNAPSHOT / 1024 / 1024
        )));
    }
    Ok(())
}

/// `check_snapshot(files)` (`:282`).
///
/// # Errors
/// The `SpecError` text of Python.
pub fn check_snapshot(files: &Files) -> Result<()> {
    let entries: Vec<(&str, Option<&[u8]>)> = files
        .iter()
        .map(|(p, d)| (p.as_str(), Some(d.as_slice())))
        .collect();
    check_snapshot_entries(&entries)
}

fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push(char::from(DIGITS[usize::from(b >> 4)]));
        out.push(char::from(DIGITS[usize::from(b & 15)]));
    }
    out
}

/// `sha256(data).hexdigest()`.
#[must_use]
pub fn sha256_hex(data: &[u8]) -> String {
    hex(&Sha256::digest(data))
}

/// `snapshot_hash(files)` (`:303`): sha256 over, for each path in code point order, `path + NUL +
/// sha256-hex(raw bytes) + "\n"`. Not JSON.
#[must_use]
pub fn snapshot_hash(files: &Files) -> String {
    let mut paths: Vec<&String> = files.keys().collect();
    // Byte order of UTF-8 is code point order, which is how Python sorts str.
    paths.sort();
    let mut h = Sha256::new();
    for path in paths {
        if let Some(data) = files.get(path) {
            h.update(path.as_bytes());
            h.update([0u8]);
            h.update(sha256_hex(data).as_bytes());
            h.update(b"\n");
        }
    }
    hex(&h.finalize())
}

/// `text_of(files, path)` (`:310`).
///
/// # Errors
/// `missing file {path}`; a `UnicodeDecodeError` (not reachable after `check_snapshot`).
pub fn text_of(files: &Files, path: &str) -> Result<String> {
    let Some(data) = files.get(path) else {
        return Err(Error::spec(format!("missing file {path}")));
    };
    String::from_utf8(data.clone()).map_err(|e| {
        Error::crash(
            "UnicodeDecodeError",
            format!("'utf-8' codec can't decode {}: {e}", repr(path)),
        )
    })
}
