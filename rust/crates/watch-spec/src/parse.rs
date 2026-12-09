//! `parse` (`watch_spec.py:755-819`): a snapshot becomes a checked [`Spec`].

use pyjson::{Dict, PyStr, Value};

use crate::check::{Files, check_snapshot, num, only, snapshot_hash, str_list, text, text_of};
use crate::consts::{LIMITS, MAX_STEPS, NAME_RE, USES_RE};
use crate::error::{Error, Result};
use crate::py::{dict_of, get, has, repr, repr_str};
use crate::step::{check_social_shape, is_social_spec, step};
use crate::trigger::trigger;

/// `[limits]` after defaults (`LIMIT_DEFAULTS`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Limits {
    /// Runs a day.
    pub runs_per_day: i64,
    /// AI calls a day.
    pub llm_calls_per_day: i64,
    /// Actions a day.
    pub actions_per_day: i64,
    /// Seconds a run may take.
    pub run_timeout: i64,
}

impl Limits {
    /// `(name, value)` in `LIMIT_DEFAULTS` order.
    #[must_use]
    pub fn pairs(&self) -> [(&'static str, i64); 4] {
        [
            ("runs_per_day", self.runs_per_day),
            ("llm_calls_per_day", self.llm_calls_per_day),
            ("actions_per_day", self.actions_per_day),
            ("run_timeout", self.run_timeout),
        ]
    }
}

/// `watch_spec.Spec`. Triggers and steps are dicts in Python's shape and key order (see the crate docs).
#[derive(Debug, Clone)]
pub struct Spec {
    /// The watcher's name.
    pub name: String,
    /// The description (stripped).
    pub description: String,
    /// Checked triggers.
    pub triggers: Vec<Value>,
    /// Checked steps.
    pub steps: Vec<Value>,
    /// The limits.
    pub limits: Limits,
    /// The snapshot.
    pub files: Files,
    /// `snapshot_hash(files)`.
    pub hash: String,
    /// Personal info entries/fields it may use (by reference only).
    pub uses: Vec<String>,
}

impl Spec {
    /// `Spec.social`: reads the owner's Instagram/Threads web session; nothing of what its steps see is kept.
    #[must_use]
    pub fn social(&self) -> bool {
        is_social_spec(&self.steps)
    }
}

fn lossy(s: &PyStr) -> String {
    s.to_string_lossy().into_owned()
}

/// `parse(files, expected_name)` (`:778`): checks a snapshot and returns the spec it describes.
///
/// # Errors
/// The `SpecError` text of Python (the first problem found, in Python's order), `watcher.toml: <tomllib's text>`
/// for a document that is not TOML; a crash ([`Error::Crash`]) for what Python does not catch (`RecursionError`,
/// `ValueError` for a 4301-digit decimal integer, a `TypeError` for a trigger `type` that is a list or table).
pub fn parse(files: &Files, expected_name: Option<&str>) -> Result<Spec> {
    check_snapshot(files)?;
    let doc = text_of(files, "watcher.toml")?;
    // `except tomllib.TOMLDecodeError` is the only exception `parse` catches; the others (RecursionError for a
    // document nested past Python's limit, ValueError for a decimal integer of more than 4300 digits) are crashes.
    let raw = match pytoml::loads(&doc) {
        Ok(table) => pytoml::Value::Table(table).to_json(),
        Err(pytoml::LoadError::Decode(m)) => return Err(Error::spec(format!("watcher.toml: {m}"))),
        Err(pytoml::LoadError::Python {
            error_type,
            message,
        }) => return Err(Error::crash(error_type, message)),
    };
    let Value::Dict(raw) = &raw else {
        return Err(Error::crash("TypeError", "tomllib returned no table"));
    };
    only(
        raw,
        &["name", "description", "triggers", "steps", "limits", "uses"],
        "watcher.toml",
    )?;
    let name = match get(raw, "name") {
        Value::Str(n) if NAME_RE.is_full_py(n)? => lossy(n),
        _ => {
            return Err(Error::spec(
                "name: lowercase letters, digits, - or _ (up to 40)",
            ));
        }
    };
    if let Some(expected) = expected_name
        && name != expected
    {
        return Err(Error::spec(format!(
            "name in watcher.toml is {}, expected {}",
            repr(&name),
            repr(expected)
        )));
    }
    let description = lossy(&text(get(raw, "description"), "description", 500, false)?);
    let no_uses = Value::List(Vec::new());
    let uses_in = if has(raw, "uses") {
        get(raw, "uses")
    } else {
        &no_uses
    };
    let uses = str_list(uses_in, "uses", 60, 20)?;
    for u in &uses {
        if !USES_RE.is_full_py(u)? {
            return Err(Error::spec(format!(
                "uses: {} isn't a personal info entry or field (like home.location, me.email, card-main)",
                repr_str(u)
            )));
        }
    }
    let triggers_in = match get(raw, "triggers") {
        Value::List(l) if (1..=5).contains(&l.len()) => l,
        _ => return Err(Error::spec("a watcher needs 1-5 [[triggers]]")),
    };
    let triggers = triggers_in
        .iter()
        .enumerate()
        .map(|(i, t)| trigger(t, i))
        .collect::<Result<Vec<_>>>()?;
    let steps_in = match get(raw, "steps") {
        Value::List(l) if (1..=MAX_STEPS).contains(&l.len()) => l,
        _ => {
            return Err(Error::spec(format!(
                "a watcher needs 1-{MAX_STEPS} [[steps]]"
            )));
        }
    };
    let mut steps: Vec<Value> = Vec::with_capacity(steps_in.len());
    let mut ids: Vec<String> = Vec::with_capacity(steps_in.len());
    for (i, s) in steps_in.iter().enumerate() {
        let checked = step(s, i, &ids, files)?;
        let id = dict_of(&checked).map_or_else(String::new, |d| match get(d, "id") {
            Value::Str(id) => lossy(id),
            _ => String::new(),
        });
        ids.push(id);
        steps.push(checked);
    }
    let empty = Value::Dict(Dict::new());
    let limits_raw = if has(raw, "limits") {
        get(raw, "limits")
    } else {
        &empty
    };
    let Value::Dict(limits_raw) = limits_raw else {
        return Err(Error::spec("[limits] must be a table"));
    };
    let names: Vec<&str> = LIMITS.iter().map(|l| l.0).collect();
    only(limits_raw, &names, "[limits]")?;
    let mut limit_values = [0i64; 4];
    for (slot, (k, default, (lo, hi))) in limit_values.iter_mut().zip(LIMITS) {
        let given = if has(limits_raw, k) {
            get(limits_raw, k).clone()
        } else {
            Value::int(default)
        };
        *slot = num(&given, &format!("limits.{k}"), lo, hi)? as i64;
    }
    let limits = Limits {
        runs_per_day: limit_values[0],
        llm_calls_per_day: limit_values[1],
        actions_per_day: limit_values[2],
        run_timeout: limit_values[3],
    };
    check_social_shape(&steps)?;
    // Every file must be used: an unused script would be approved without anyone reading it in context.
    let mut used: Vec<String> = vec!["watcher.toml".to_owned()];
    for s in steps.iter().filter_map(dict_of) {
        for field in ["run", "prompt", "template"] {
            if let Value::Str(p) = get(s, field) {
                used.push(lossy(p));
            }
        }
    }
    let mut unused: Vec<&String> = files.keys().filter(|p| !used.contains(p)).collect();
    unused.sort();
    if !unused.is_empty() {
        let list: Vec<&str> = unused.iter().map(|p| p.as_str()).collect();
        return Err(Error::spec(format!(
            "files not used by any step: {} (remove them)",
            list.join(", ")
        )));
    }
    Ok(Spec {
        name,
        description,
        triggers,
        steps,
        limits,
        files: files.clone(),
        hash: snapshot_hash(files),
        uses: uses.iter().map(lossy).collect(),
    })
}
