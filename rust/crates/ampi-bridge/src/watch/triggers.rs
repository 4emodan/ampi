//! Triggers: each poll returns (new items, new memory). Port of `src/assistant_bridge/watch/triggers.py`.
//!
//! The first poll of a trigger only records what exists. Memory formats match the old watchers' (seen / last /
//! last_id+peer_id / seen+channels), so their state carries over.
//!
//! Everything dynamic is a [`pyjson::Value`] and every Python quirk of the code is kept (see the vectors in
//! `tests/vectors/watch_{triggers,time,poll}.json`): a `KeyError` where the trigger lacks a key, the order in which
//! requests are sent before the error, `bool(x)` of replies, `isinstance(x, int)` accepting a bool, sets of mixed
//! values, `int()` of text, and so on.

use std::collections::{HashMap, HashSet};
use std::time::Duration;

use pyjson::{Dict, PyInt, PyStr, Value};
use sha2::{Digest, Sha256};
use watch_spec::consts::DAYS;
use watch_spec::py::{self, get, key, obj, set, truthy};

use super::pydt::{self, Dt, Naive};
use super::{Ask, AskTg, Browse, PyError};
use crate::zone::{ZoneError, zone};

/// `SEEN_MAX`: ids kept in a memory.
pub const SEEN_MAX: usize = 2000;
/// `MAX_ITEMS`: items per poll; the rest come next time.
pub const MAX_ITEMS: usize = 50;
/// `GMAIL_PER_POLL`: one run per email: fewer per check.
pub const GMAIL_PER_POLL: usize = 20;
/// `REGEX_TIMEOUT`: seconds the ignore patterns of a web trigger may take on a page.
pub const REGEX_TIMEOUT: u64 = 10;
/// `LATE_LIMIT`: how late (wall-clock) a `time.at` slot may still fire, in microseconds (3 hours).
pub const LATE_LIMIT_US: i128 = 3 * 3600 * 1_000_000;
/// `WEB_TEXT_MAX`: characters of a page that are looked at.
pub const WEB_TEXT_MAX: usize = 60_000;

// ----------------------------------------------------------------------------------------------- Python helpers

fn s(text: &str) -> Value {
    Value::str(text)
}

fn uint(n: usize) -> Value {
    Value::int(i64::try_from(n).unwrap_or(i64::MAX))
}

fn str_list(items: &[PyStr]) -> Value {
    Value::List(items.iter().map(|p| Value::Str(p.clone())).collect())
}

/// `d[k]` on a trigger.
fn item<'a>(v: &'a Value, k: &str) -> Result<&'a Value, PyError> {
    match v {
        Value::Dict(d) => d.get(&key(k)).ok_or_else(|| PyError::key_error(k)),
        other => Err(py::subscript_error(other).into()),
    }
}

/// `v.get` where `v` must be a dict (a reply or a memory).
fn dict_of(v: &Value) -> Result<&Dict, PyError> {
    match v {
        Value::Dict(d) => Ok(d),
        other => Err(py::attribute_error(other, "get").into()),
    }
}

/// `d.get(k, default)`.
fn get_or<'a>(d: &'a Dict, k: &str, default: &'a Value) -> &'a Value {
    d.get(&key(k)).unwrap_or(default)
}

/// `iter(v)` of a value: the items of a list, the characters of a str, the keys of a dict.
fn iter_values(v: &Value) -> Result<Vec<Value>, PyError> {
    match v {
        Value::List(l) => Ok(l.clone()),
        Value::Str(text) => Ok(text
            .code_points()
            .map(|cp| {
                let mut c = PyStr::new();
                let _ = c.push_code_point(cp);
                Value::Str(c)
            })
            .collect()),
        Value::Dict(d) => Ok(d.keys().map(|k| Value::Str(k.clone())).collect()),
        other => Err(py::not_iterable(other).into()),
    }
}

/// `[i for i in v if isinstance(i, str)]`.
fn iter_strs(v: &Value) -> Result<Vec<PyStr>, PyError> {
    Ok(iter_values(v)?
        .into_iter()
        .filter_map(|x| match &x {
            Value::Str(p) => Some(p.clone()),
            _ => None,
        })
        .collect())
}

/// `set(values)` reduced to its strs (a str is equal to nothing else), refusing what cannot be hashed.
fn str_set(values: &[Value]) -> Result<HashSet<PyStr>, PyError> {
    let mut out = HashSet::new();
    for v in values {
        if let Some(e) = py::unhashable(v) {
            return Err(e.into());
        }
        if let Value::Str(p) = v {
            out.insert(p.clone());
        }
    }
    Ok(out)
}

/// `list(dict.fromkeys(values))`: duplicates (by Python `==`) out, the first one wins.
fn dedupe(values: Vec<Value>) -> Result<Vec<Value>, PyError> {
    let mut seen_str: HashSet<PyStr> = HashSet::new();
    let mut others: Vec<Value> = Vec::new();
    let mut out = Vec::with_capacity(values.len());
    for v in values {
        if let Some(e) = py::unhashable(&v) {
            return Err(e.into());
        }
        match &v {
            Value::Str(p) => {
                if !seen_str.insert(p.clone()) {
                    continue;
                }
            }
            other => {
                if others.iter().any(|o| py::eq(o, other)) {
                    continue;
                }
                others.push(other.clone());
            }
        }
        out.push(v);
    }
    Ok(out)
}

/// `str(v)` as a Python str.
fn str_of(v: &Value) -> PyStr {
    match v {
        Value::Str(p) => p.clone(),
        other => PyStr::from(py::str_of(other)),
    }
}

/// `isinstance(v, int)`: a bool is an int.
fn is_int(v: &Value) -> bool {
    matches!(v, Value::Int(_) | Value::Bool(_))
}

/// `state or {}`, then something with `.get`: `None` for a falsy state.
fn state_dict(state: Option<&Value>) -> Result<Option<&Dict>, PyError> {
    match state {
        Some(v) if truthy(v) => Ok(Some(dict_of(v)?)),
        _ => Ok(None),
    }
}

fn state_get<'a>(sd: Option<&'a Dict>, k: &str) -> &'a Value {
    sd.map_or(&py::NULL, |d| get(d, k))
}

/// `state or {}` as a value.
fn state_or_empty(state: Option<&Value>) -> Value {
    match state {
        Some(v) if truthy(v) => v.clone(),
        _ => Value::Dict(Dict::new()),
    }
}

// ----------------------------------------------------------------------------------------------------- _fresh

/// `_fresh(ids, state, cap)` (`triggers.py:41`): `(new ids, new memory)` or `([], baseline memory)` on the first
/// poll. Ids over the cap stay unseen and come next time.
///
/// # Errors
/// What Python raises for a state that is not a dict, a `seen` that cannot be iterated or holds a list or dict.
pub fn fresh(
    ids: &[PyStr],
    state: Option<&Value>,
    cap: usize,
) -> Result<(Vec<PyStr>, Value), PyError> {
    let Some(state) = state else {
        let head: Vec<PyStr> = ids.iter().take(SEEN_MAX).cloned().collect();
        return Ok((Vec::new(), obj(vec![("seen", str_list(&head))])));
    };
    let sd = dict_of(state)?;
    let empty = Value::List(Vec::new());
    let old = iter_values(get_or(sd, "seen", &empty))?;
    let seen = str_set(&old)?;
    let mut new: Vec<PyStr> = Vec::new();
    let mut taken: HashSet<&PyStr> = HashSet::new();
    for i in ids {
        if !seen.contains(i) && taken.insert(i) {
            new.push(i.clone());
        }
    }
    new.truncate(cap);
    let in_new: HashSet<&PyStr> = new.iter().collect();
    let mut merged: Vec<Value> = new.iter().map(|p| Value::Str(p.clone())).collect();
    for v in old {
        let drop = matches!(&v, Value::Str(p) if in_new.contains(p));
        if !drop {
            merged.push(v);
        }
    }
    merged.truncate(SEEN_MAX);
    let mut mem = sd.clone();
    set(&mut mem, "seen", Value::List(merged));
    Ok((new, Value::Dict(mem)))
}

// ---------------------------------------------------------------------------------------------- _filter_lines

fn collapse(line: &[u32]) -> PyStr {
    let mut out = PyStr::new();
    let mut first = true;
    for word in line.split(|&cp| pytext::chars::isspace(cp)) {
        if word.is_empty() {
            continue;
        }
        if !first {
            out.push_str(" ");
        }
        first = false;
        for &cp in word {
            let _ = out.push_code_point(cp);
        }
    }
    out
}

/// `text.splitlines()` over code points.
fn splitlines(cps: &[u32]) -> Vec<&[u32]> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i < cps.len() {
        if pytext::chars::is_line_break(cps[i]) {
            lines.push(&cps[start..i]);
            if cps[i] == 0x0D && cps.get(i + 1) == Some(&0x0A) {
                i += 1;
            }
            start = i + 1;
        }
        i += 1;
    }
    if start < cps.len() {
        lines.push(&cps[start..]);
    }
    lines
}

/// `_filter_lines(text, ignore)` (`triggers.py:140`): the lines of a page with their whitespace collapsed, without
/// the empty ones and the ones any `ignore` pattern (a regular expression, `re.I`) finds.
///
/// `ignore` is walked when the first non-empty line is checked, and a pattern is compiled when it is first used,
/// so an invalid one raises only if a line reaches it (as in Python).
///
/// # Errors
/// `TypeError` for an `ignore` that is not iterable or holds a non-str, `re.error` for an invalid pattern.
pub fn filter_lines(text: &PyStr, ignore: &Value) -> Result<Vec<PyStr>, PyError> {
    let cps: Vec<u32> = text.code_points().collect();
    let mut out = Vec::new();
    let mut patterns: Option<Vec<Value>> = None;
    let mut compiled: Vec<Option<pytext::PyRegex>> = Vec::new();
    for raw in splitlines(&cps) {
        let line = collapse(raw);
        if line.is_empty() {
            continue;
        }
        if patterns.is_none() {
            let list = iter_values(ignore)?;
            compiled = list.iter().map(|_| None).collect();
            patterns = Some(list);
        }
        let list = patterns.as_deref().unwrap_or(&[]);
        let hay = py::searchable(&line);
        let mut drop = false;
        for (n, p) in list.iter().enumerate() {
            let Value::Str(src) = p else {
                return Err(PyError::type_error(
                    "first argument must be string or compiled pattern",
                ));
            };
            if compiled[n].is_none() {
                let rx = pytext::PyRegex::new(&py::searchable(src), pytext::Flags::I)?;
                compiled[n] = Some(rx);
            }
            let Some(rx) = &compiled[n] else { continue };
            let found = rx.search(&hay).map_err(|e| {
                if e.kind == pytext::ErrorKind::BacktrackLimit {
                    PyError::new("TimeoutError", "the pattern ran out of its step budget")
                } else {
                    PyError::from(e)
                }
            })?;
            if found.is_some() {
                drop = true;
                break;
            }
        }
        if !drop {
            out.push(line);
        }
    }
    Ok(out)
}

// -------------------------------------------------------------------------------------------- describe_item

/// `describe_item(item)` (`triggers.py:215`): one line for logs and run lists.
#[must_use]
pub fn describe_item(item: &Value) -> String {
    let Value::Dict(d) = item else {
        return String::new();
    };
    for k in ["subject", "slot", "url", "chat", "id", "time"] {
        let v = get(d, k);
        if truthy(v) {
            let text = str_of(v);
            return format!("{k}: {}", py::head(&text, 80).to_string_lossy());
        }
    }
    let count = get(d, "count");
    if truthy(count) {
        return format!("{} item(s)", py::str_of(count));
    }
    String::new()
}

// ---------------------------------------------------------------------------------------------------- _every

/// `_every(t, state, now)` (`triggers.py:154`): fires when `state["next"]` is due; missed ticks collapse into one.
///
/// # Errors
/// What Python raises: `KeyError` (`minutes`), `TypeError`/`ValueError`/`OverflowError` for a period that is no
/// number or too large, `ZeroDivisionError` for a period of zero that is due, `ValueError` for a `next` that is no
/// ISO time, `TypeError` for naive and aware times.
pub fn every(t: &Value, state: Option<&Value>, now: &Dt) -> Result<(Vec<Value>, Value), PyError> {
    let sd = state_dict(state)?;
    let nxt = state_get(sd, "next");
    let period = pydt::minutes(item(t, "minutes")?)?;
    if matches!(nxt, Value::Null) {
        let next = now.add_us(period)?;
        return Ok((Vec::new(), obj(vec![("next", s(&next.isoformat()))])));
    }
    let Value::Str(text) = nxt else {
        return Err(PyError::type_error("fromisoformat: argument must be str"));
    };
    let due = Dt::from_isoformat(&text.to_string_lossy())?;
    if now.lt(&due)? {
        return Ok((Vec::new(), state_or_empty(state)));
    }
    let k = pydt::ratio_trunc(now.diff_us(&due)?, period)? + 1;
    // a period is at most 8.64e19 microseconds and a ratio at most 3.2e17: the product fits an i128
    let step = pydt::check_delta(period * k)?;
    let following = due.add_us(step)?;
    Ok((
        vec![obj(vec![("time", s(&now.isoformat()))])],
        obj(vec![("next", s(&following.isoformat()))]),
    ))
}

// ------------------------------------------------------------------------------------------------------ _at

pub fn zone_error(e: ZoneError) -> PyError {
    match e {
        ZoneError::NotFound(m) => PyError::new("ZoneInfoNotFoundError", py::repr(&m)),
        ZoneError::Invalid(m) => PyError::value_error(m),
        ZoneError::Crash(c) => PyError::new(c.error_type, c.message),
    }
}

/// `x in container` for a str `x`: a list by `==`, a str by substring, a dict by key.
fn contains(container: &Value, x: &str) -> Result<bool, PyError> {
    match container {
        Value::List(l) => Ok(l
            .iter()
            .any(|v| matches!(v, Value::Str(p) if p.as_str() == Some(x)))),
        Value::Str(h) => Ok(h.to_string_lossy().contains(x)),
        Value::Dict(d) => Ok(d.contains_key(&key(x))),
        other => Err(PyError::type_error(format!(
            "argument of type '{}' is not iterable",
            other.type_name()
        ))),
    }
}

/// `int(text)` as a number the datetime checks can range-test (an int beyond i128 saturates).
fn int_for_range(text: &str) -> Result<i128, PyError> {
    let n: PyInt = pydt::int_of_str(text)?;
    Ok(n.to_string().parse::<i128>().unwrap_or(if n.is_negative() {
        i128::MIN
    } else {
        i128::MAX
    }))
}

/// `hh, mm = map(int, slot_text.split(":"))`.
fn parse_slot(slot: &Value) -> Result<(i128, i128), PyError> {
    let Value::Str(text) = slot else {
        return Err(py::attribute_error(slot, "split").into());
    };
    let lossy = text.to_string_lossy();
    let mut parts = lossy.split(':');
    let hh = int_for_range(parts.next().unwrap_or(""))?;
    let Some(second) = parts.next() else {
        return Err(PyError::value_error(
            "not enough values to unpack (expected 2, got 1)",
        ));
    };
    let mm = int_for_range(second)?;
    if let Some(third) = parts.next() {
        int_for_range(third)?;
        return Err(PyError::value_error(
            "too many values to unpack (expected 2)",
        ));
    }
    Ok((hh, mm))
}

/// `_at(t, state, now_utc, tz_name)` (`triggers.py:168`): a slot of `t["at"]` (wall-clock times in `tz_name`, on the
/// days of `t["days"]`) fires once, up to three hours late.
///
/// Python compares and subtracts the slot and `now` of one `ZoneInfo` as **wall clocks**: across a change of the
/// clocks `slot <= now` and `now - due > LATE_LIMIT` differ from what instants would say, and so does this.
/// `now` is the local wall clock of the instant; the item's `time` is its true offset.
///
/// # Errors
/// What Python raises: an unknown zone, `KeyError` for `days` or `at`, `AttributeError`/`ValueError` for a slot,
/// `TypeError` for a `last` that is not a str.
pub fn at(
    t: &Value,
    state: Option<&Value>,
    now_utc: &Dt,
    tz_name: &str,
) -> Result<(Vec<Value>, Value), PyError> {
    let tz = zone(tz_name).map_err(zone_error)?;
    let instant = now_utc.instant_us().unwrap_or(now_utc.wall.unix_us());
    let ts = jiff::Timestamp::from_microsecond(instant)
        .map_err(|_| PyError::overflow("date value out of range"))?;
    let offset_secs = i64::from(tz.to_offset(ts).seconds());
    let now = Naive::from_unix_us(instant + offset_secs * 1_000_000)?;
    let mut due: Option<Naive> = None;
    for day_offset in [1i64, 0] {
        let day = now.sub_days(day_offset)?;
        if !contains(item(t, "days")?, DAYS[day.weekday()])? {
            continue;
        }
        for slot_text in iter_values(item(t, "at")?)? {
            let (hh, mm) = parse_slot(&slot_text)?;
            let (y, mo, d) = day.ymd();
            let slot = Naive::new(i128::from(y), i128::from(mo), i128::from(d), hh, mm, 0, 0)?;
            if slot <= now {
                due = Some(slot);
            }
        }
    }
    let Some(due) = due else {
        let kept = state_dict(state)?.cloned().unwrap_or_default();
        return Ok((Vec::new(), Value::Dict(kept)));
    };
    let new_key = PyStr::from(due.key_text().as_str());
    let Some(state_value) = state else {
        // the first check only records the slot: nothing already past counts as news
        return Ok((Vec::new(), obj(vec![("last", Value::Str(new_key))])));
    };
    let empty = Value::str("");
    match get_or(dict_of(state_value)?, "last", &empty) {
        Value::Str(last) if *last >= new_key => {
            return Ok((Vec::new(), obj(vec![("last", Value::Str(last.clone()))])));
        }
        Value::Str(_) => {}
        other => {
            return Err(PyError::type_error(format!(
                "'>=' not supported between instances of '{}' and 'str'",
                other.type_name()
            )));
        }
    }
    let new_state = obj(vec![("last", Value::Str(new_key))]);
    if now.diff_us(due) > LATE_LIMIT_US {
        return Ok((Vec::new(), new_state));
    }
    let local = Dt {
        wall: now,
        offset_us: Some(offset_secs * 1_000_000),
    };
    Ok((
        vec![obj(vec![
            ("slot", s(&due.slot_text())),
            ("timezone", s(tz_name)),
            ("time", s(&local.isoformat())),
        ])],
        new_state,
    ))
}

// --------------------------------------------------------------------------------------------------- poll

/// `_run(ask, op, args)` (`triggers.py:33`): one op through the trusted bridge path; the reply must be `ok`.
async fn run(ask: &dyn Ask, op: &str, args: Value) -> Result<Value, PyError> {
    let request = obj(vec![
        ("cmd", s("run")),
        (
            "ops",
            Value::List(vec![obj(vec![("op", s(op)), ("args", args)])]),
        ),
    ]);
    let resp = ask.ask(request).await?;
    let d = dict_of(&resp)?;
    if !truthy(get(d, "ok")) {
        let e = get(d, "error");
        let text = if truthy(e) {
            py::str_of(e)
        } else {
            format!("{op} failed")
        };
        return Err(PyError::trigger(text));
    }
    Ok(resp)
}

fn ids_of(resp: &Value) -> Result<Vec<PyStr>, PyError> {
    let empty = Value::List(Vec::new());
    iter_strs(get_or(dict_of(resp)?, "ids", &empty))
}

fn text_of(show: &Value) -> Result<Value, PyError> {
    let empty = Value::str("");
    Ok(get_or(dict_of(show)?, "text", &empty).clone())
}

fn batch_item(ids: &[PyStr], text: Value) -> Value {
    obj(vec![
        ("ids", str_list(ids)),
        ("count", uint(ids.len())),
        ("text", text),
    ])
}

/// `poll(t, state, ask=, ask_tg=, browse=, tz=, clock=)` (`triggers.py:55`): the new items of a trigger and its new
/// memory. `now` is what `clock()` returns (called only by `time.every` and `time.at`).
///
/// # Errors
/// [`PyError`]: a `TriggerError` where the other side said no, whatever an asker raised, and the exceptions Python
/// raises on a trigger or a reply of the wrong shape.
pub async fn poll(
    t: &Value,
    state: Option<&Value>,
    ask: &dyn Ask,
    ask_tg: &dyn AskTg,
    browse: &dyn Browse,
    tz: &str,
    now: &Dt,
) -> Result<(Vec<Value>, Value), PyError> {
    let kind = item(t, "type")?;
    let kind_text = match kind {
        Value::Str(p) => p.to_string_lossy().into_owned(),
        _ => String::new(),
    };
    let is_str = matches!(kind, Value::Str(_));
    match (is_str, kind_text.as_str()) {
        (true, "time.every") => every(t, state, now),
        (true, "time.at") => at(t, state, now, tz),
        (true, "manual") => Ok((Vec::new(), state_or_empty(state))),
        (true, "gmail.new") => poll_gmail(t, state, ask).await,
        (true, "todoist.new") => poll_todoist(t, state, ask).await,
        (true, "telegram.new") => poll_telegram(t, state, ask_tg).await,
        (true, "device.notification") => poll_device(t, state, ask).await,
        (true, "youtube.new") => poll_youtube(t, state, ask).await,
        (true, k @ ("threads.reply" | "instagram.comment")) => {
            poll_social(t, state, ask, k == "threads.reply").await
        }
        (true, "web.change") => poll_web(t, state, browse).await,
        _ => Err(PyError::trigger(format!(
            "unknown trigger {}",
            py::str_of(kind)
        ))),
    }
}

async fn poll_gmail(
    t: &Value,
    state: Option<&Value>,
    ask: &dyn Ask,
) -> Result<(Vec<Value>, Value), PyError> {
    let args = obj(vec![
        ("query", item(t, "query")?.clone()),
        ("limit", Value::int(200)),
    ]);
    let resp = run(ask, "gmail.ids", args).await?;
    // Anyone can email: one run per email is capped harder, so a flood can't become many runs at once.
    let batch = truthy(item(t, "batch")?);
    let (new, mem) = fresh(
        &ids_of(&resp)?,
        state,
        if batch { MAX_ITEMS } else { GMAIL_PER_POLL },
    )?;
    if new.is_empty() {
        return Ok((Vec::new(), mem));
    }
    if batch {
        let show = run(ask, "gmail.show", obj(vec![("ids", str_list(&new))])).await?;
        return Ok((vec![batch_item(&new, text_of(&show)?)], mem));
    }
    let meta = run(ask, "gmail.meta", obj(vec![("ids", str_list(&new))])).await?;
    let no_items = Value::List(Vec::new());
    let entries = iter_values(get_or(dict_of(&meta)?, "items", &no_items))?;
    let mut table: HashMap<PyStr, Dict> = HashMap::new();
    for m in &entries {
        let Value::Dict(md) = m else { continue };
        let id = get(md, "id");
        if let Some(e) = py::unhashable(id) {
            return Err(e.into());
        }
        if let Value::Str(p) = id {
            table.insert(p.clone(), md.clone());
        }
    }
    let mut items = Vec::new();
    for i in &new {
        let mut d = Dict::new();
        set(&mut d, "id", Value::Str(i.clone()));
        if let Some(md) = table.get(i) {
            for (k, v) in md {
                if k.as_str() != Some("id") {
                    d.insert(k.clone(), v.clone());
                }
            }
        }
        items.push(Value::Dict(d));
    }
    Ok((items, mem))
}

async fn poll_todoist(
    t: &Value,
    state: Option<&Value>,
    ask: &dyn Ask,
) -> Result<(Vec<Value>, Value), PyError> {
    let filter = item(t, "filter")?.clone();
    let resp = run(
        ask,
        "todoist.ids",
        obj(vec![("filter", filter.clone()), ("limit", Value::int(500))]),
    )
    .await?;
    let (new, mem) = fresh(&ids_of(&resp)?, state, MAX_ITEMS)?;
    if new.is_empty() {
        return Ok((Vec::new(), mem));
    }
    if truthy(item(t, "batch")?) {
        let show = run(
            ask,
            "todoist.show",
            obj(vec![("ids", str_list(&new)), ("filter", filter)]),
        )
        .await?;
        return Ok((vec![batch_item(&new, text_of(&show)?)], mem));
    }
    let mut items = Vec::new();
    for i in &new {
        let show = run(
            ask,
            "todoist.show",
            obj(vec![
                ("ids", str_list(std::slice::from_ref(i))),
                ("filter", filter.clone()),
            ]),
        )
        .await?;
        items.push(obj(vec![
            ("id", Value::Str(i.clone())),
            ("text", text_of(&show)?),
        ]));
    }
    Ok((items, mem))
}

async fn poll_telegram(
    t: &Value,
    state: Option<&Value>,
    ask_tg: &dyn AskTg,
) -> Result<(Vec<Value>, Value), PyError> {
    let sd = state_dict(state)?;
    let after = state_get(sd, "last_id").clone();
    let chat_cfg = item(t, "chat")?;
    let Value::Str(chat_text) = chat_cfg else {
        return Err(py::attribute_error(chat_cfg, "startswith").into());
    };
    let chat = if chat_text.as_wtf8().starts_with(b"@") {
        chat_cfg.clone()
    } else {
        let peer = state_get(sd, "peer_id");
        if truthy(peer) {
            peer.clone()
        } else {
            chat_cfg.clone()
        }
    };
    let request = obj(vec![
        ("cmd", s("since")),
        ("chat", chat),
        ("after_id", after.clone()),
    ]);
    let resp = ask_tg.ask_tg(request).await?;
    let d = dict_of(&resp)?;
    let ok_default = Value::Bool(true);
    if !truthy(get_or(d, "ok", &ok_default)) && truthy(get(d, "error")) {
        return Err(PyError::trigger(py::str_of(get(d, "error"))));
    }
    let last_id = get_or(d, "last_id", &after).clone();
    let peer_id = {
        let p = get(d, "peer_id");
        if truthy(p) {
            p.clone()
        } else {
            state_get(sd, "peer_id").clone()
        }
    };
    let mem = obj(vec![("last_id", last_id), ("peer_id", peer_id)]);
    if matches!(after, Value::Null) || !truthy(get(d, "count")) {
        return Ok((Vec::new(), mem));
    }
    let empty = Value::str("");
    let item = obj(vec![
        ("chat", get_or(d, "chat", chat_cfg).clone()),
        ("count", get(d, "count").clone()),
        ("text", get_or(d, "text", &empty).clone()),
        ("more", Value::Bool(truthy(get(d, "more")))),
        ("last_id", get(d, "last_id").clone()),
    ]);
    Ok((vec![item], mem))
}

async fn poll_device(
    t: &Value,
    state: Option<&Value>,
    ask: &dyn Ask,
) -> Result<(Vec<Value>, Value), PyError> {
    // Notifications on Ampi's own phone from one app. The phone keeps the last 200 in memory, numbered per start.
    let old_empty = Dict::new();
    let old: &Dict = match state {
        Some(v) if truthy(v) => dict_of(v)?,
        _ => &old_empty,
    };
    let seq = get(old, "seq");
    let after = if truthy(seq) {
        Value::Int(pydt::int_of_value(seq)?)
    } else {
        Value::int(0)
    };
    let boot = get(old, "boot");
    let boot_text = if truthy(boot) {
        Value::Str(str_of(boot))
    } else {
        s("")
    };
    let args = obj(vec![
        ("after", after),
        ("boot", boot_text),
        ("app", item(t, "app")?.clone()),
    ]);
    let resp = run(ask, "device.events", args).await?;
    let d = dict_of(&resp)?;
    let last = get(d, "last");
    let zero = Value::int(0);
    let empty = Value::str("");
    let mem_seq = if is_int(last) {
        last.clone()
    } else {
        get_or(old, "seq", &zero).clone()
    };
    let rboot = get(d, "boot");
    let mem_boot = if matches!(rboot, Value::Str(_)) {
        rboot.clone()
    } else {
        get_or(old, "boot", &empty).clone()
    };
    if state.is_none() {
        // the first check only notes where the phone is: nothing already there counts as new
        let newest = get(d, "newest");
        let seq = if is_int(newest) {
            newest.clone()
        } else {
            mem_seq
        };
        return Ok((Vec::new(), obj(vec![("seq", seq), ("boot", mem_boot)])));
    }
    let mem = obj(vec![("seq", mem_seq), ("boot", mem_boot)]);
    let events = get(d, "events");
    let mut items: Vec<Value> = Vec::new();
    if truthy(events) {
        for e in iter_values(events)? {
            let Value::Dict(ed) = &e else { continue };
            items.push(obj(vec![
                ("app", get(ed, "app").clone()),
                ("title", get_or(ed, "title", &empty).clone()),
                ("text", get_or(ed, "text", &empty).clone()),
                ("time", get(ed, "time").clone()),
            ]));
        }
    }
    items.truncate(MAX_ITEMS);
    if truthy(item(t, "batch")?) && !items.is_empty() {
        let mut lines = Vec::new();
        for i in &items {
            let Value::Dict(id) = i else { continue };
            let mut line = str_of(get(id, "title"));
            line.push_str(": ");
            line.push_py(&str_of(get(id, "text")));
            lines.push(line);
        }
        let text = py::join("\n", &lines);
        return Ok((
            vec![obj(vec![
                ("app", item(t, "app")?.clone()),
                ("count", uint(items.len())),
                ("text", Value::Str(text)),
            ])],
            mem,
        ));
    }
    Ok((items, mem))
}

async fn poll_youtube(
    t: &Value,
    state: Option<&Value>,
    ask: &dyn Ask,
) -> Result<(Vec<Value>, Value), PyError> {
    let resp = run(
        ask,
        "youtube.ids",
        obj(vec![("source", item(t, "channels")?.clone())]),
    )
    .await?;
    let d = dict_of(&resp)?;
    let none = Value::List(Vec::new());
    let mut pairs: Vec<(PyStr, PyStr)> = Vec::new();
    for p in iter_values(get_or(d, "pairs", &none))? {
        if let Value::List(l) = &p
            && let [Value::Str(a), Value::Str(b)] = l.as_slice()
        {
            pairs.push((a.clone(), b.clone()));
        }
    }
    let ok = iter_strs(get_or(d, "channels_ok", &none))?;
    let Some(state) = state else {
        let videos: Vec<PyStr> = pairs
            .iter()
            .map(|(v, _)| v.clone())
            .take(SEEN_MAX)
            .collect();
        let channels: Vec<PyStr> = ok.iter().take(SEEN_MAX).cloned().collect();
        return Ok((
            Vec::new(),
            obj(vec![
                ("seen", str_list(&videos)),
                ("channels", str_list(&channels)),
            ]),
        ));
    };
    let sd = dict_of(state)?;
    let old_seen = iter_values(get_or(sd, "seen", &none))?;
    let seen = str_set(&old_seen)?;
    let known = iter_values(get_or(sd, "channels", &none))?;
    let known_set = str_set(&known)?;
    // channels read for the first time: their uploads are backlog, not news
    let fresh_channels: HashSet<&PyStr> = ok.iter().filter(|c| !known_set.contains(*c)).collect();
    let absorbed: Vec<Value> = pairs
        .iter()
        .filter(|(v, c)| fresh_channels.contains(c) && !seen.contains(v))
        .map(|(v, _)| Value::Str(v.clone()))
        .collect();
    let new_all: Vec<Value> = pairs
        .iter()
        .filter(|(v, c)| !fresh_channels.contains(c) && !seen.contains(v))
        .map(|(v, _)| Value::Str(v.clone()))
        .collect();
    let mut new = dedupe(new_all)?;
    new.truncate(MAX_ITEMS);
    let mut seen_all = new.clone();
    seen_all.extend(absorbed);
    seen_all.extend(old_seen);
    let mut seen_mem = dedupe(seen_all)?;
    seen_mem.truncate(SEEN_MAX);
    let mut chan_all = known;
    chan_all.extend(ok.iter().map(|c| Value::Str(c.clone())));
    let mut chan_mem = dedupe(chan_all)?;
    if chan_mem.len() > SEEN_MAX {
        chan_mem.drain(..chan_mem.len() - SEEN_MAX);
    }
    let mem = obj(vec![
        ("seen", Value::List(seen_mem)),
        ("channels", Value::List(chan_mem)),
    ]);
    if new.is_empty() {
        return Ok((Vec::new(), mem));
    }
    let new_ids: Vec<PyStr> = new
        .iter()
        .filter_map(|v| match v {
            Value::Str(p) => Some(p.clone()),
            _ => None,
        })
        .collect();
    let channel_of: HashMap<&PyStr, &PyStr> = pairs.iter().map(|(v, c)| (v, c)).collect();
    if truthy(item(t, "batch")?) {
        let show = run(ask, "youtube.show", obj(vec![("ids", str_list(&new_ids))])).await?;
        return Ok((vec![batch_item(&new_ids, text_of(&show)?)], mem));
    }
    let mut items = Vec::new();
    for v in &new_ids {
        let show = run(
            ask,
            "youtube.show",
            obj(vec![("ids", str_list(std::slice::from_ref(v)))]),
        )
        .await?;
        let channel = channel_of.get(v).map_or_else(PyStr::new, |c| (*c).clone());
        items.push(obj(vec![
            ("id", Value::Str(v.clone())),
            ("channel", Value::Str(channel)),
            ("text", text_of(&show)?),
        ]));
    }
    Ok((items, mem))
}

async fn poll_social(
    t: &Value,
    state: Option<&Value>,
    ask: &dyn Ask,
    threads: bool,
) -> Result<(Vec<Value>, Value), PyError> {
    let (op, query) = if threads {
        ("threads", "replies")
    } else {
        ("instagram", "comments")
    };
    let resp = run(ask, &format!("{op}.ids"), obj(vec![("query", s(query))])).await?;
    let (mut new, mem) = fresh(&ids_of(&resp)?, state, MAX_ITEMS)?;
    if new.is_empty() {
        return Ok((Vec::new(), mem));
    }
    new.truncate(30); // strangers write these: a flood mustn't become many runs
    let show = run(
        ask,
        &format!("{op}.show"),
        obj(vec![("ids", str_list(&new))]),
    )
    .await?;
    if truthy(item(t, "batch")?) {
        return Ok((vec![batch_item(&new, text_of(&show)?)], mem));
    }
    let text = text_of(&show)?;
    let items = new
        .iter()
        .take(10)
        .map(|i| obj(vec![("id", Value::Str(i.clone())), ("text", text.clone())]))
        .collect();
    Ok((items, mem))
}

/// `UnicodeEncodeError` of `str.encode()` for a str with a lone surrogate; `None` when it encodes.
fn utf8_encode_error(text: &PyStr) -> Option<PyError> {
    let cps: Vec<u32> = text.code_points().collect();
    let start = cps.iter().position(|cp| (0xD800..=0xDFFF).contains(cp))?;
    let mut end = start;
    while cps
        .get(end + 1)
        .is_some_and(|cp| (0xD800..=0xDFFF).contains(cp))
    {
        end += 1;
    }
    let what = if end == start {
        format!("character '\\u{:04x}' in position {start}", cps[start])
    } else {
        format!("characters in position {start}-{end}")
    };
    Some(PyError::new(
        "UnicodeEncodeError",
        format!("'utf-8' codec can't encode {what}: surrogates not allowed"),
    ))
}

async fn poll_web(
    t: &Value,
    state: Option<&Value>,
    browse: &dyn Browse,
) -> Result<(Vec<Value>, Value), PyError> {
    let url = item(t, "url")?.clone();
    let page = browse.browse(url.clone()).await?;
    let pd = dict_of(&page)?;
    if !truthy(get(pd, "ok")) {
        let e = get(pd, "error");
        return Err(PyError::trigger(if truthy(e) {
            py::str_of(e)
        } else {
            "the page couldn't be read".to_owned()
        }));
    }
    let empty = Value::str("");
    let text = py::head(&str_of(get_or(pd, "text", &empty)), WEB_TEXT_MAX);
    // The page is written by others and the patterns could backtrack badly: filter off the event loop, with a time
    // limit (a stuck pattern then fails this check instead of freezing the bridge).
    let ignore = match t {
        Value::Dict(d) => d
            .get(&key("ignore"))
            .cloned()
            .unwrap_or(Value::List(Vec::new())),
        _ => Value::List(Vec::new()),
    };
    let job = tokio::task::spawn_blocking(move || filter_lines(&text, &ignore));
    let lines = match tokio::time::timeout(Duration::from_secs(REGEX_TIMEOUT), job).await {
        Err(_) => {
            return Err(PyError::trigger(
                "the ignore patterns took too long on this page",
            ));
        }
        Ok(Err(e)) => return Err(PyError::new("RuntimeError", e.to_string())),
        Ok(Ok(Err(e))) if e.error_type == "TimeoutError" => {
            return Err(PyError::trigger(
                "the ignore patterns took too long on this page",
            ));
        }
        Ok(Ok(r)) => r?,
    };
    let joined = py::join("\n", &lines);
    if let Some(e) = utf8_encode_error(&joined) {
        return Err(e);
    }
    let digest = {
        let mut h = Sha256::new();
        h.update(joined.as_wtf8());
        h.finalize()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
    };
    let kept: Vec<PyStr> = lines.iter().take(3000).cloned().collect();
    let mem = obj(vec![("hash", s(&digest)), ("lines", str_list(&kept))]);
    let Some(state) = state else {
        return Ok((Vec::new(), mem));
    };
    let sd = dict_of(state)?;
    if py::eq(get(sd, "hash"), &s(&digest)) {
        return Ok((Vec::new(), state.clone()));
    }
    let none = Value::List(Vec::new());
    let old_lines = iter_values(get_or(sd, "lines", &none))?;
    let old = str_set(&old_lines)?;
    let new_set: HashSet<&PyStr> = lines.iter().collect();
    let added: Vec<PyStr> = lines
        .iter()
        .filter(|l| !old.contains(*l))
        .take(200)
        .cloned()
        .collect();
    let removed: Vec<Value> = iter_values(get_or(sd, "lines", &none))?
        .into_iter()
        .filter(|l| !matches!(l, Value::Str(p) if new_set.contains(p)))
        .take(200)
        .collect();
    let text = py::head(&joined, 20_000);
    Ok((
        vec![obj(vec![
            ("url", url),
            ("added", str_list(&added)),
            ("removed", Value::List(removed)),
            ("text", Value::Str(text)),
        ])],
        mem,
    ))
}
