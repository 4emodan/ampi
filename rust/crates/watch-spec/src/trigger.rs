//! Triggers (`watch_spec.py:517-573`): `_trigger` and `trigger_identity`.

use std::collections::BTreeSet;

use pyjson::{Dict, DumpOptions, PyStr, Value, dumps};

use crate::check::{boolean, num, only, str_list, text};
use crate::consts::{APP_RE, DAYS, HTTPS_URL_RE, TELEGRAM_APP_RE, TIME_RE, TRIGGERS, trigger_info};
use crate::error::{Error, Result};
use crate::pat::{CompileFailure, compile_check};
use crate::py::{self, get, has, key, repr, repr_value, set, unhashable};

const COMMON: [&str; 4] = ["type", "batch", "ttl_minutes", "latest_only"];

fn names(items: impl IntoIterator<Item = &'static str>) -> String {
    items.into_iter().collect::<Vec<_>>().join(", ")
}

/// `_trigger(t, i)` (`:517`): one `[[triggers]]` table, checked and with its defaults filled in.
///
/// # Errors
/// The `SpecError` text of Python; `TypeError: unhashable type` for a `type` that is a list or table, as
/// Python's dict lookup raises it.
pub fn trigger(t: &Value, i: usize) -> Result<Value> {
    let where_ = format!("triggers[{i}]");
    let bad_type = || {
        Error::spec(format!(
            "{where_}: type must be one of {}",
            names(TRIGGERS.iter().map(|x| x.name))
        ))
    };
    let Value::Dict(d) = t else {
        return Err(bad_type());
    };
    let kind_value = get(d, "type");
    if let Some(e) = unhashable(kind_value) {
        return Err(e);
    }
    let info = match kind_value {
        Value::Str(s) => s.as_str().and_then(trigger_info),
        _ => None,
    }
    .ok_or_else(bad_type)?;
    let kind = info.name;
    let mut out = Dict::new();
    set(&mut out, "type", Value::str(kind));
    match kind {
        "time.every" => {
            let allowed = [&COMMON[..], &["minutes"]].concat();
            only(d, &allowed, &where_)?;
            let minutes = num(
                get(d, "minutes"),
                &format!("{where_}.minutes"),
                1.0,
                10080.0,
            )?;
            set(&mut out, "minutes", Value::Float(minutes));
        }
        "time.at" => {
            let allowed = [&COMMON[..], &["at", "days"]].concat();
            only(d, &allowed, &where_)?;
            let at = str_list(get(d, "at"), &format!("{where_}.at"), 5, 24)?;
            let mut all_times = !at.is_empty();
            for x in &at {
                all_times &= TIME_RE.is_full_py(x)?;
            }
            if !all_times {
                return Err(Error::spec(format!(
                    "{where_}: at = [\"HH:MM\", ...] (24-hour)"
                )));
            }
            let default_days = py::str_list(DAYS);
            let days_in = if has(d, "days") {
                get(d, "days")
            } else {
                &default_days
            };
            let mut days = Vec::new();
            for x in str_list(days_in, &format!("{where_}.days"), 9, 7)? {
                let lowered = pytext::strs::lower(&py::searchable(&x));
                days.push(lowered.chars().take(3).collect::<String>());
            }
            if days.is_empty() || days.iter().any(|x| !DAYS.contains(&x.as_str())) {
                return Err(Error::spec(format!(
                    "{where_}: days from {}",
                    DAYS.join(", ")
                )));
            }
            // sorted(set(at)): code point order, duplicates gone.
            let at_sorted: BTreeSet<PyStr> = at.into_iter().collect();
            set(
                &mut out,
                "at",
                Value::List(at_sorted.into_iter().map(Value::Str).collect()),
            );
            set(
                &mut out,
                "days",
                Value::List(days.iter().map(|x| Value::str(x)).collect()),
            );
        }
        "manual" => only(d, &COMMON, &where_)?,
        _ => {
            let mut allowed: Vec<&str> = COMMON.to_vec();
            allowed.push("every_minutes");
            if let Some(src) = info.source {
                allowed.push(src);
            }
            if kind == "web.change" {
                allowed.push("ignore");
            }
            only(d, &allowed, &where_)?;
            if let Some(src) = info.source {
                let v = text(get(d, src), &format!("{where_}.{src}"), 500, false)?;
                set(&mut out, src, Value::Str(v));
            }
            let shown = |name: &str| match get(&out, name) {
                Value::Str(s) => py::searchable(s).into_owned(),
                _ => String::new(),
            };
            if kind == "device.notification" {
                let app = shown("app");
                let lowered = pytext::strs::lower(&app);
                if !APP_RE.is_full(&app)? || TELEGRAM_APP_RE.is_search(&lowered)? {
                    return Err(Error::spec(format!(
                        "{where_}.app: an app's package name, like com.wolt.android (not Telegram's)"
                    )));
                }
            }
            if kind == "web.change" {
                if !HTTPS_URL_RE.is_full(&shown("url"))? {
                    return Err(Error::spec(format!(
                        "{where_}.url: a fixed https:// address"
                    )));
                }
                let given = if has(d, "ignore") {
                    get(d, "ignore").clone()
                } else {
                    Value::List(Vec::new())
                };
                let ignore = str_list(&given, &format!("{where_}.ignore"), 200, 20)?;
                for p in &ignore {
                    check_ignore(p, &where_)?;
                }
                set(
                    &mut out,
                    "ignore",
                    Value::List(ignore.into_iter().map(Value::Str).collect()),
                );
            }
            let (default, minimum) = info.every.unwrap_or((0, 0));
            let every = if has(d, "every_minutes") {
                get(d, "every_minutes").clone()
            } else {
                Value::int(default)
            };
            let minutes = num(
                &every,
                &format!("{where_}.every_minutes"),
                minimum as f64,
                1440.0,
            )?;
            set(&mut out, "every_minutes", Value::Float(minutes));
        }
    }
    let flag = |name: &str, default: bool| -> Result<bool> {
        if has(d, name) {
            boolean(get(d, name), &format!("{where_}.{name}"))
        } else {
            Ok(default)
        }
    };
    let batch = flag("batch", false)?;
    set(&mut out, "batch", Value::Bool(batch));
    let latest = flag(
        "latest_only",
        matches!(kind, "web.change" | "time.every" | "time.at"),
    )?;
    set(&mut out, "latest_only", Value::Bool(latest));
    let ttl = if has(d, "ttl_minutes") {
        get(d, "ttl_minutes").clone()
    } else {
        Value::int(24 * 60)
    };
    let ttl = num(
        &ttl,
        &format!("{where_}.ttl_minutes"),
        1.0,
        f64::from(30 * 24 * 60),
    )?;
    set(&mut out, "ttl_minutes", Value::Float(ttl));
    Ok(Value::Dict(out))
}

/// `re.compile(p)` of one `ignore` pattern (`:553`): accepted exactly when Python accepts it.
fn check_ignore(p: &PyStr, where_: &str) -> Result<()> {
    let shown = py::repr_str(p);
    let Some(src) = p.as_str() else {
        return Err(Error::spec(format!(
            "{where_}.ignore: regular expression {shown} can't be checked by this program: it holds a lone surrogate"
        )));
    };
    match compile_check(src) {
        Ok(()) => Ok(()),
        Err(CompileFailure::Python(e)) => Err(Error::spec(format!(
            "{where_}.ignore: bad regular expression {shown}: {e}"
        ))),
        Err(CompileFailure::Unsupported(e)) => Err(Error::spec(format!(
            "{where_}.ignore: regular expression {shown} can't be run by this program: {e}"
        ))),
    }
}

/// `trigger_identity(t)` (`:567`): what a trigger's memory belongs to: its type and source (and for `time.at`
/// its times and days), not its interval. The first 16 hex digits of the sha256 of `json.dumps(ident,
/// sort_keys=True)`.
///
/// # Errors
/// A `KeyError` for a missing `type`, source field, `at` or `days`, or an unknown `type`; a `TypeError` for a
/// `type` that is a list or table: the exceptions Python raises on such a trigger (the Python code does not
/// guard against them; a trigger from `parse` never causes one).
pub fn trigger_identity(t: &Value) -> Result<String> {
    let Value::Dict(d) = t else {
        return Err(Error::crash(
            "TypeError",
            format!("'{}' object is not subscriptable", t.type_name()),
        ));
    };
    let ty = d
        .get(&key("type"))
        .ok_or_else(|| Error::key_error("'type'"))?;
    if let Some(e) = unhashable(ty) {
        return Err(e);
    }
    let info = match ty {
        Value::Str(s) => s.as_str().and_then(trigger_info),
        _ => None,
    }
    .ok_or_else(|| Error::key_error(repr_value(ty)))?;
    let mut ident = Dict::new();
    set(&mut ident, "type", ty.clone());
    let field = |name: &str| -> Result<Value> {
        d.get(&key(name))
            .cloned()
            .ok_or_else(|| Error::key_error(repr(name)))
    };
    if let Some(src) = info.source {
        set(&mut ident, src, field(src)?);
    }
    if info.name == "time.at" {
        set(&mut ident, "at", field("at")?);
        set(&mut ident, "days", field("days")?);
    }
    let json = dumps(&Value::Dict(ident), &DumpOptions::sorted())
        .map_err(|e| Error::crash("ValueError", e.to_string()))?;
    let mut digest = crate::check::sha256_hex(json.as_bytes());
    digest.truncate(16);
    Ok(digest)
}
