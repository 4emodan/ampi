//! Running one watcher run: the steps in order, from an approved snapshot. Port of
//! `src/assistant_bridge/watch/pipeline.py` (the `Pipeline` class), as methods of [`Engine`] (Python injects the
//! services; here they are the engine's own).
//!
//! Everything a step does to the outside world goes through ampi-tools (`watch.run`), which checks it against the
//! manifest it computed itself. Scripts run in the sandbox. LLM steps are claude runs: structured ones without any
//! tools, agent ones with exactly the approved tools and no permission tool.
//!
//! **Interrupts.** A run is stopped by its [`CancelToken`] (a timeout, or the bridge stopping), never by dropping the
//! future that runs a `claude` child (S2). Python's `asyncio.CancelledError` is [`Stop::Cancelled`]; an exception that
//! is not a `StepError` (a `KeyError` from a template, a `binascii.Error`) is [`Stop::Crash`] and leaves the run as
//! Python does: the worker catches it and marks the item failed.

use std::future::Future;
use std::time::Instant;

use pyjson::{Dict, DumpOptions, PyStr, Value};
use watch_spec::consts::{TEST_STUB_OPS, is_write, not_for_watchers};
use watch_spec::permissions::OUTSIDE_TOOLS;
use watch_spec::py::{self, get, has, obj, set, str_of, truthy};

use super::engine::{
    Active, Engine, RunState, chars_head, chars_tail, new_uuid, req, sv, take_dict,
};
use super::helpers::{self, APPROVAL_TTL};
use super::{PyError, b64, social_stub};
use crate::clock;
use crate::runner::{CancelToken, RunError, RunResult, Turn};

/// Why a run ended in the middle of a step, other than by a `StepError`.
#[derive(Debug)]
pub enum Stop {
    /// `asyncio.CancelledError`: the token was cancelled (the run timed out, or the bridge is stopping).
    Cancelled,
    /// An exception that is not a `StepError`: its text for the log.
    Crash(String),
}

impl From<watch_spec::Error> for Stop {
    fn from(e: watch_spec::Error) -> Self {
        Stop::Crash(match e {
            watch_spec::Error::Spec(m) => format!("SpecError: {m}"),
            watch_spec::Error::Crash {
                error_type,
                message,
            } => format!("{error_type}: {message}"),
        })
    }
}

impl From<PyError> for Stop {
    fn from(e: PyError) -> Self {
        Stop::Crash(format!("{}: {}", e.error_type, e.message))
    }
}

/// What ends a step.
#[derive(Debug)]
enum Fail {
    /// `StepError(text)`.
    Step(String),
    /// `Parked(approval, text)`: the action waits for the owner.
    Parked(i64, String),
    /// Not a step failure.
    Stop(Stop),
}

impl From<Stop> for Fail {
    fn from(s: Stop) -> Self {
        Fail::Stop(s)
    }
}

impl From<watch_spec::Error> for Fail {
    fn from(e: watch_spec::Error) -> Self {
        Fail::Stop(e.into())
    }
}

impl From<PyError> for Fail {
    fn from(e: PyError) -> Self {
        Fail::Stop(e.into())
    }
}

fn step_err<T>(text: impl Into<String>) -> Result<T, Fail> {
    Err(Fail::Step(text.into()))
}

/// What `resume` carries into [`Engine::pipeline_run`] (`{"step": i, "result": {...}}`).
pub struct Resume {
    /// The step index.
    pub step: usize,
    /// `{"status": done|failed|rejected|expired, "text": ...}`.
    pub result: Dict,
}

/// Runs `fut` unless the token is cancelled first (for the calls that may simply be dropped: a socket call).
async fn cancellable<T>(token: &CancelToken, fut: impl Future<Output = T>) -> Result<T, Stop> {
    tokio::select! {
        biased;
        () = token.cancelled() => Err(Stop::Cancelled),
        v = fut => Ok(v),
    }
}

fn dumps_plain(v: &Value) -> Result<String, PyError> {
    pyjson::dumps(v, &DumpOptions::no_ascii())
        .map_err(|e| PyError::from(watch_spec::Error::from_dump(&e)))
}

fn dumps_indent(v: &Value) -> Result<String, PyError> {
    pyjson::dumps(
        v,
        &DumpOptions {
            ensure_ascii: false,
            indent: Some(1),
            ..DumpOptions::default()
        },
    )
    .map_err(|e| PyError::from(watch_spec::Error::from_dump(&e)))
}

fn dict_ref(v: &Value) -> Option<&Dict> {
    match v {
        Value::Dict(d) => Some(d),
        _ => None,
    }
}

/// `step[key]` of a validated step.
fn field<'a>(s: &'a Value, k: &str) -> &'a Value {
    dict_ref(s).map_or(&py::NULL, |d| get(d, k))
}

fn field_str(s: &Value, k: &str) -> String {
    str_of(field(s, k))
}

fn has_key(s: &Value, k: &str) -> bool {
    dict_ref(s).is_some_and(|d| has(d, k))
}

/// `int(v)` of a validated number field.
fn field_i64(s: &Value, k: &str) -> i64 {
    match field(s, k) {
        Value::Int(n) => n.to_i64().unwrap_or(0),
        Value::Bool(b) => i64::from(*b),
        Value::Float(f) => *f as i64,
        _ => 0,
    }
}

fn field_f64(s: &Value, k: &str) -> f64 {
    match field(s, k) {
        Value::Int(n) => n.to_f64().unwrap_or(0.0),
        Value::Bool(b) => f64::from(u8::from(*b)),
        Value::Float(f) => *f,
        _ => 0.0,
    }
}

fn list_of(v: &Value) -> Vec<Value> {
    match v {
        Value::List(l) => l.clone(),
        _ => Vec::new(),
    }
}

fn millis(t0: Instant) -> Value {
    Value::int(i64::try_from(t0.elapsed().as_millis()).unwrap_or(i64::MAX))
}

impl Engine {
    // --- the run ------------------------------------------------------------------------------

    /// `Pipeline.run(w, st, start, resume)`: runs steps from `start`; returns the final status: `ok`, `stopped`,
    /// `failed` or `parked:<approval>`.
    ///
    /// # Errors
    /// [`Stop`]: the run was cancelled, or something that is no `StepError` was raised.
    pub async fn pipeline_run(
        &self,
        w: &Active,
        st: &mut RunState,
        start: usize,
        mut resume: Option<Resume>,
        token: &CancelToken,
    ) -> Result<String, Stop> {
        let steps = w.spec.steps.clone();
        let mut i = start;
        while i < steps.len() {
            let s = &steps[i];
            let t0 = Instant::now();
            let mut entry = Dict::new();
            set(&mut entry, "id", field(s, "id").clone());
            set(&mut entry, "type", field(s, "type").clone());
            set(&mut entry, "at", sv(&clock::iso(jiff::Timestamp::now())));
            let done: Result<Value, Fail> = if resume.as_ref().is_some_and(|r| r.step == i) {
                match resume.take() {
                    Some(r) => self.resume_step(w, st, s, &r, token).await,
                    None => Ok(Value::Null),
                }
            } else if watch_spec::condition(field(s, "when"), &st.ctx)? {
                self.step(w, st, s, &mut entry, token).await
            } else {
                set(&mut entry, "status", sv("skipped"));
                set(&mut entry, "ms", Value::int(0));
                st.log.push(Value::Dict(entry));
                i += 1;
                continue;
            };
            match done {
                Err(Fail::Stop(stop)) => return Err(stop),
                Err(Fail::Parked(approval, _)) => {
                    set(&mut entry, "status", sv("parked"));
                    set(&mut entry, "approval", Value::int(approval));
                    set(&mut entry, "ms", millis(t0));
                    st.log.push(Value::Dict(entry));
                    return Ok(format!("parked:{approval}"));
                }
                Err(Fail::Step(e)) => {
                    set(&mut entry, "status", sv("error"));
                    set(&mut entry, "error", sv(&chars_head(&e, 2000)));
                    set(&mut entry, "ms", millis(t0));
                    st.log.push(Value::Dict(entry));
                    let id = field_str(s, "id");
                    if field_str(s, "on_error") == "continue" {
                        let cut = obj(vec![("error", sv(&chars_head(&e, 2000)))]);
                        st.steps_mut().insert(py::key(&id), cut);
                        i += 1;
                        continue;
                    }
                    st.set_ctx("error", sv(&format!("step {id}: {e}")));
                    return Ok("failed".to_owned());
                }
                Ok(out) => {
                    set(&mut entry, "status", sv("ok"));
                    set(&mut entry, "ms", millis(t0));
                    set(&mut entry, "output", Value::Str(helpers::clip(&out)?));
                    st.log.push(Value::Dict(entry));
                    st.steps_mut()
                        .insert(py::key(&field_str(s, "id")), out.clone());
                    if let Value::Dict(d) = &out
                        && matches!(get(d, "stop"), Value::Bool(true))
                    {
                        return Ok("stopped".to_owned());
                    }
                    i += 1;
                }
            }
        }
        Ok("ok".to_owned())
    }

    /// `Pipeline._step`.
    async fn step(
        &self,
        w: &Active,
        st: &mut RunState,
        s: &Value,
        entry: &mut Dict,
        token: &CancelToken,
    ) -> Result<Value, Fail> {
        let kind = field_str(s, "type");
        match kind.as_str() {
            "script" => self.script(w, st, s, entry, token).await,
            "llm" => {
                if field_str(s, "mode") == "structured" {
                    self.structured(w, st, s, entry, token).await
                } else {
                    self.agent(w, st, s, entry, token).await
                }
            }
            "adapter" => {
                let args = watch_spec::render(field(s, "args"), &st.ctx)?;
                set(
                    entry,
                    "input",
                    Value::Str(helpers::clip(&obj(vec![
                        ("op", field(s, "op").clone()),
                        ("args", args.clone()),
                    ]))?),
                );
                let op = field_str(s, "op");
                self.action(w, st, &field_str(s, "id"), &op, &args, None, token)
                    .await
                    .map(Value::Dict)
            }
            "notify" => {
                let body = if has_key(s, "template") {
                    Value::str(&watch_spec::check::text_of(
                        &w.spec.files,
                        &field_str(s, "template"),
                    )?)
                } else {
                    field(s, "text").clone()
                };
                // In Markdown messages, text from outside (emails, AI answers) can't form links or code: a stranger
                // mustn't be able to put a disguised link into a message from Ampi.
                let format = field_str(s, "format");
                let rendered = if format == "markdown" {
                    let ctx = helpers::defang(&st.ctx, w.spec.social())?;
                    watch_spec::render(&body, &ctx)?
                } else {
                    watch_spec::render(&body, &st.ctx)?
                };
                let text = match &rendered {
                    Value::Str(p) => p.to_string_lossy().into_owned(),
                    other => dumps_plain(other)?,
                };
                set(entry, "input", Value::Str(helpers::clip(&sv(&text))?));
                if st.test {
                    st.previews.push(text.clone());
                    return Ok(obj(vec![
                        ("sent", Value::Bool(false)),
                        ("preview", sv(&chars_head(&text, 4000))),
                    ]));
                }
                let social = w.spec.social();
                let sent = cancellable(
                    token,
                    self.notify_text(&chars_head(&text, 8000), &format, Some(w.name()), social),
                )
                .await?;
                match sent {
                    Ok(()) => Ok(obj(vec![("sent", Value::Bool(true))])),
                    Err(e) => step_err(e),
                }
            }
            _ => {
                // web
                let url = field_str(s, "url");
                let page = cancellable(token, self.browse(&url)).await?;
                if !truthy(get(&page, "ok")) {
                    let e = get(&page, "error");
                    return step_err(if truthy(e) {
                        str_of(e)
                    } else {
                        "the page couldn't be read".to_owned()
                    });
                }
                let text = if has(&page, "text") {
                    str_of(get(&page, "text"))
                } else {
                    String::new()
                };
                let max = usize::try_from(field_i64(s, "max_chars")).unwrap_or(0);
                Ok(obj(vec![
                    ("text", sv(&chars_head(&text, max))),
                    ("url", sv(&url)),
                ]))
            }
        }
    }

    // --- scripts --------------------------------------------------------------------------------

    /// `Pipeline._script`.
    async fn script(
        &self,
        w: &Active,
        st: &mut RunState,
        s: &Value,
        entry: &mut Dict,
        token: &CancelToken,
    ) -> Result<Value, Fail> {
        let args = watch_spec::render(field(s, "args"), &st.ctx)?;
        let ctx = dict_ref(&st.ctx).cloned().unwrap_or_default();
        let input = obj(vec![
            ("args", args.clone()),
            ("item", get(&ctx, "item").clone()),
            ("steps", get(&ctx, "steps").clone()),
            ("run", get(&ctx, "run").clone()),
            ("watcher", get(&ctx, "watcher").clone()),
        ]);
        set(
            entry,
            "input",
            Value::Str(helpers::clip(&obj(vec![("args", args)]))?),
        );
        let mut space = Dict::new();
        for (p, d) in st.space.iter() {
            space.insert(py::key(p), sv(&b64::encode(d)));
        }
        let request = obj(vec![
            (
                "code",
                sv(&watch_spec::check::text_of(
                    &w.spec.files,
                    &field_str(s, "run"),
                )?),
            ),
            ("input", input),
            ("timeout", field(s, "timeout").clone()),
            ("space", Value::Dict(space)),
        ]);
        let resp = cancellable(token, self.sandbox(&request, field_f64(s, "timeout"))).await?;
        if truthy(get(&resp, "stderr")) {
            let e = str_of(get(&resp, "stderr"));
            set(entry, "stderr", sv(&chars_tail(&e, 2000)));
        }
        if !truthy(get(&resp, "ok")) {
            let e = get(&resp, "error");
            return step_err(if truthy(e) {
                str_of(e)
            } else {
                "the script failed".to_owned()
            });
        }
        let Some(mut out) = take_dict(get(&resp, "output").clone()) else {
            return step_err("the script must print one JSON object");
        };
        let changes = get(&resp, "space_changes");
        if truthy(changes) && !matches!(changes, Value::Dict(_)) {
            // `(resp.get("space_changes") or {}).items()`
            return Err(PyError::new(
                "AttributeError",
                format!("'{}' object has no attribute 'items'", changes.type_name()),
            )
            .into());
        }
        if let Value::Dict(changes) = changes {
            for (path, data) in changes {
                let path = path.to_string_lossy().into_owned();
                watch_spec::check_path(&path)?;
                if matches!(data, Value::Null) {
                    st.space.remove(&path);
                    st.space_dirty.insert(&path, None);
                } else {
                    let text = match data {
                        Value::Str(p) => p.to_string_lossy().into_owned(),
                        other => {
                            return Err(PyError::type_error(format!(
                                "argument should be a bytes-like object or ASCII string, not '{}'",
                                other.type_name()
                            ))
                            .into());
                        }
                    };
                    let raw =
                        b64::decode_strict(&text).map_err(|e| PyError::new(e.class, e.text))?;
                    st.space.insert(&path, raw.clone());
                    st.space_dirty.insert(&path, Some(raw));
                }
            }
        }
        let actions = out.shift_remove(&py::key("actions"));
        if let Some(actions) = actions.filter(truthy) {
            let id = field_str(s, "id");
            let list = match &actions {
                Value::List(l) if l.len() <= 10 => l.clone(),
                _ => return step_err("actions must be a list of at most 10 {op, args}"),
            };
            let declared: Vec<String> = list_of(field(s, "actions"))
                .iter()
                .map(|a| str_of(field(a, "op")))
                .collect();
            let mut undeclared: Vec<String> = Vec::new();
            for a in &list {
                if let Value::Dict(d) = a {
                    let op = str_of(get(d, "op"));
                    if !declared.contains(&op) && !undeclared.contains(&op) {
                        undeclared.push(op);
                    }
                }
            }
            undeclared.sort_by(|a, b| a.chars().cmp(b.chars()));
            if !undeclared.is_empty() {
                return step_err(format!(
                    "the script asked for {}, which step {id} doesn't declare",
                    undeclared.join(", ")
                ));
            }
            let mut results: Vec<Value> = Vec::new();
            for (k, a) in list.iter().enumerate() {
                let Value::Dict(d) = a else {
                    return step_err("each action is {\"op\": \"...\", \"args\": {...}}");
                };
                let ok = matches!(get(d, "op"), Value::Str(_))
                    && (!has(d, "args") || matches!(get(d, "args"), Value::Dict(_)));
                if !ok {
                    return step_err("each action is {\"op\": \"...\", \"args\": {...}}");
                }
                let op = str_of(get(d, "op"));
                let args = if has(d, "args") {
                    get(d, "args").clone()
                } else {
                    Value::Dict(Dict::new())
                };
                match self.action(w, st, &id, &op, &args, Some(k), token).await {
                    Ok(r) => results.push(Value::Dict(r)),
                    Err(Fail::Parked(approval, text)) => {
                        let pending = obj(vec![
                            ("out", Value::Dict(out.clone())),
                            ("actions", Value::List(list[k + 1..].to_vec())),
                            ("done", Value::List(results.clone())),
                        ]);
                        st.pending_mut().insert(py::key(&id), pending);
                        return Err(Fail::Parked(approval, text));
                    }
                    Err(e) => return Err(e),
                }
            }
            set(&mut out, "action_results", Value::List(results));
        }
        Ok(Value::Dict(out))
    }

    // --- LLM ------------------------------------------------------------------------------------

    fn input_text(s: &Value, st: &RunState) -> Result<String, Fail> {
        let rendered = watch_spec::render(field(s, "input"), &st.ctx)?;
        Ok(match &rendered {
            Value::Str(p) => p.to_string_lossy().into_owned(),
            other => dumps_indent(other)?,
        })
    }

    /// `Pipeline._structured`.
    async fn structured(
        &self,
        w: &Active,
        st: &mut RunState,
        s: &Value,
        entry: &mut Dict,
        token: &CancelToken,
    ) -> Result<Value, Fail> {
        let text_in = Self::input_text(s, st)?;
        set(entry, "input", Value::Str(helpers::clip(&sv(&text_in))?));
        let schema = field(s, "schema");
        let task = watch_spec::check::text_of(&w.spec.files, &field_str(s, "prompt"))?;
        let fields = watch_spec::schema_prompt(schema)?;
        let system = helpers::structured_system(&fields, &PyStr::from(task.as_str()))
            .to_string_lossy()
            .into_owned();
        let prompt = format!(
            "Input:\n{}",
            helpers::untrusted(&sv(&text_in))?.to_string_lossy()
        );
        let json_schema = pyjson::dumps(
            &watch_spec::json_schema_for(schema)?,
            &DumpOptions::default(),
        )
        .map_err(|e| PyError::from(watch_spec::Error::from_dump(&e)))?;
        let model = field_str(s, "model");
        let sid = field_str(s, "id");
        let mut last_error = String::new();
        let permit = tokio::select! {
            biased;
            () = token.cancelled() => return Err(Stop::Cancelled.into()),
            p = self.slots.structured.acquire() => p,
        };
        let _permit = permit.map_err(|e| PyError::new("RuntimeError", e.to_string()))?;
        for _attempt in 0..2 {
            st.llm_calls += 1;
            let retry = if last_error.is_empty() {
                String::new()
            } else {
                format!(
                    "\n\nYour previous answer was invalid ({last_error}). Answer with the JSON object only."
                )
            };
            let mut turn = Turn::new(
                &format!("{prompt}{retry}"),
                self.workspace.clone(),
                &new_uuid()?,
            );
            turn.model = Some(model.clone());
            turn.tools = Some(String::new());
            turn.system_prompt = Some(system.clone());
            turn.json_schema = Some(json_schema.clone());
            turn.origin = Some(format!("{}#{sid}", w.origin()));
            turn.semaphore = false;
            if w.spec.social() {
                // Direct messages: no transcript of this call on disk (it is never resumed).
                turn.extra_args = vec!["--no-session-persistence".to_owned()];
                turn.setting_sources = Some(String::new());
            }
            let result = self.run_claude(&turn, token).await?;
            if !result.ok {
                return step_err(format!(
                    "the AI call failed: {}",
                    result.error.as_deref().unwrap_or("None")
                ));
            }
            let parsed = match watch_spec::json_from_text(&result.text) {
                Ok(v) => v,
                Err(watch_spec::schema::JsonFromTextError::Recursion(m)) => {
                    return Err(Stop::Crash(format!("RecursionError: {m}")).into());
                }
                Err(e) => {
                    last_error = chars_head(e.message(), 200);
                    continue;
                }
            };
            match watch_spec::check_output(schema, &parsed) {
                Ok(out) => {
                    set(entry, "model", sv(&model));
                    return Ok(out);
                }
                Err(watch_spec::Error::Spec(m)) => last_error = chars_head(&m, 200),
                Err(e) => return Err(e.into()),
            }
        }
        step_err(format!(
            "the AI's answer didn't fit the schema: {last_error}"
        ))
    }

    /// `Pipeline._agent`.
    async fn agent(
        &self,
        w: &Active,
        st: &mut RunState,
        s: &Value,
        entry: &mut Dict,
        token: &CancelToken,
    ) -> Result<Value, Fail> {
        let text_in = Self::input_text(s, st)?;
        set(entry, "input", Value::Str(helpers::clip(&sv(&text_in))?));
        let sid = field_str(s, "id");
        if st.test {
            st.previews.push(format!(
                "(agent step {sid} isn't run in a test: it could act)"
            ));
            return Ok(obj(vec![("text", sv("")), ("tested", Value::Bool(false))]));
        }
        let task = watch_spec::check::text_of(&w.spec.files, &field_str(s, "prompt"))?;
        let mut system = helpers::agent_system(&PyStr::from(w.name()), &PyStr::from(task.as_str()))
            .to_string_lossy()
            .into_owned();
        let has_schema = has_key(s, "schema");
        if has_schema {
            system.push_str("\n\nEnd your answer with ONLY a JSON object with these fields:\n");
            system.push_str(&watch_spec::schema_prompt(field(s, "schema"))?.to_string_lossy());
        }
        let tool_values = list_of(field(s, "tools"));
        if watch_spec::step::agent_acts(&tool_values, field(s, "actions"))? {
            // Its own actions go straight to ampi-tools; count it as acting so a failure is never retried blindly.
            st.actions += 1;
            self.mark_acting(&st.run_id, st.actions)?;
        }
        let mut tools: Vec<String> = tool_values.iter().map(str_of).collect();
        if tools.iter().any(|t| {
            OUTSIDE_TOOLS
                .iter()
                .any(|(_, cut)| cut.contains(&t.as_str()))
        }) {
            // (What ampi-tools itself offers, it refuses by itself.)
            let got = cancellable(
                token,
                self.tools(
                    req(vec![("cmd", sv("watch.settings")), ("name", sv(w.name()))]),
                    300.0,
                ),
            )
            .await?;
            let off: Vec<String> = if truthy(get(&got, "ok")) {
                list_of(get(&got, "off")).iter().map(str_of).collect()
            } else {
                OUTSIDE_TOOLS.iter().map(|(g, _)| (*g).to_owned()).collect()
            };
            tools.retain(|t| {
                !off.iter().any(|a| {
                    OUTSIDE_TOOLS
                        .iter()
                        .any(|(g, cut)| g == a && cut.contains(&t.as_str()))
                })
            });
        }
        let permit = tokio::select! {
            biased;
            () = token.cancelled() => return Err(Stop::Cancelled.into()),
            p = self.slots.agent.acquire() => p,
        };
        let _permit = permit.map_err(|e| PyError::new("RuntimeError", e.to_string()))?;
        st.llm_calls += 1;
        let mut turn = Turn::new(
            &format!(
                "Input:\n{}",
                helpers::untrusted(&sv(&text_in))?.to_string_lossy()
            ),
            self.workspace.clone(),
            &new_uuid()?,
        );
        turn.model = Some(field_str(s, "model"));
        turn.allowed_tools = tools;
        turn.append_system_prompt = Some(system);
        // files from emails: the owner's private chat only
        turn.extra_denied = vec!["Read(./inbox/mail/**)".to_owned()];
        turn.origin = Some(format!("{}#{sid}", w.origin()));
        let result = self.run_claude(&turn, token).await?;
        if !result.ok {
            return step_err(format!(
                "the agent failed: {}",
                result.error.as_deref().unwrap_or("None")
            ));
        }
        let mut out = Dict::new();
        set(&mut out, "text", sv(&result.text));
        if has_schema {
            let parsed = match watch_spec::json_from_text(&result.text) {
                Ok(v) => v,
                Err(watch_spec::schema::JsonFromTextError::Recursion(m)) => {
                    return Err(Stop::Crash(format!("RecursionError: {m}")).into());
                }
                Err(e) => {
                    return step_err(format!(
                        "the agent's answer didn't fit the schema: {}",
                        e.message()
                    ));
                }
            };
            match watch_spec::check_output(field(s, "schema"), &parsed) {
                Ok(v) => {
                    if let Some(d) = take_dict(v) {
                        for (k, v) in d {
                            out.insert(k, v);
                        }
                    }
                }
                Err(watch_spec::Error::Spec(m)) => {
                    return step_err(format!("the agent's answer didn't fit the schema: {m}"));
                }
                Err(e) => return Err(e.into()),
            }
        }
        Ok(Value::Dict(out))
    }

    async fn run_claude(&self, turn: &Turn, token: &CancelToken) -> Result<RunResult, Stop> {
        match self.bot.runner().run_turn(turn, token).await {
            Ok(r) => Ok(r),
            Err(RunError::Cancelled) => Err(Stop::Cancelled),
            Err(e) => Err(Stop::Crash(e.to_string())),
        }
    }

    // --- actions through ampi-tools ---------------------------------------------------------------

    /// `Pipeline._action`.
    #[allow(clippy::too_many_arguments)] // the arguments of the Python method, one for one
    async fn action(
        &self,
        w: &Active,
        st: &mut RunState,
        step: &str,
        op: &str,
        args: &Value,
        sub: Option<usize>,
        token: &CancelToken,
    ) -> Result<Dict, Fail> {
        if not_for_watchers(op) {
            return step_err(format!("{op} isn't available to watchers"));
        }
        let write = is_write(op);
        let ops = Value::List(vec![obj(vec![("op", sv(op)), ("args", args.clone())])]);
        let resp: Dict = if st.test {
            if write {
                st.previews.push(format!(
                    "would do: {op} {}",
                    chars_head(&dumps_plain(args)?, 500)
                ));
                return Ok(req(vec![
                    ("text", sv(&format!("(test: {op} not done)"))),
                    ("tested", Value::Bool(false)),
                ]));
            }
            if TEST_STUB_OPS.contains(&op) {
                // The owner's direct messages are never read in a test (ampi-tools refuses them outside a real
                // watcher step anyway): the test runs on the same fake inbox the unit tests use.
                st.previews
                    .push(format!("{op}: test data instead of real messages"));
                return match social_stub::stub_json(op)
                    .and_then(|j| pyjson::loads(j).ok())
                    .and_then(take_dict)
                {
                    Some(d) => Ok(d),
                    None => Err(PyError::value_error(op).into()),
                };
            }
            cancellable(
                token,
                self.tools(req(vec![("cmd", sv("run")), ("ops", ops)]), 300.0),
            )
            .await?
        } else {
            if write {
                st.actions += 1;
                self.mark_acting(&st.run_id, st.actions)?;
            }
            let idem = match sub {
                Some(k) => format!("{}:{step}:{k}", st.run_id),
                None => format!("{}:{step}", st.run_id),
            };
            cancellable(
                token,
                self.tools(
                    req(vec![
                        ("cmd", sv("watch.run")),
                        ("origin", sv(&w.origin())),
                        ("step", sv(step)),
                        ("ops", ops),
                        ("idem_key", sv(&idem)),
                        ("run", sv(&st.run_id)),
                        ("ttl_seconds", Value::int(APPROVAL_TTL)),
                        ("reason", sv(&format!("watcher {}, step {step}", w.name()))),
                    ]),
                    300.0,
                ),
            )
            .await?
        };
        let pending = truthy(get(&resp, "approval"))
            && (!has(&resp, "status")
                || matches!(get(&resp, "status"), Value::Str(p) if p.as_str() == Some("pending")));
        if pending {
            // (`approval_ok` is always true in Python's callers)
            let approval = match get(&resp, "approval") {
                Value::Int(n) => n.to_i64().unwrap_or(0),
                Value::Bool(b) => i64::from(*b),
                other => {
                    return Err(PyError::value_error(format!(
                        "invalid literal for int() with base 10: {}",
                        py::repr_value(other)
                    ))
                    .into());
                }
            };
            let text = if has(&resp, "text") {
                str_of(get(&resp, "text"))
            } else {
                String::new()
            };
            return Err(Fail::Parked(approval, text));
        }
        if !truthy(get(&resp, "ok")) {
            let e = get(&resp, "error");
            return step_err(if truthy(e) {
                str_of(e)
            } else {
                format!("{op} failed")
            });
        }
        let mut out = Dict::new();
        for (k, v) in &resp {
            if k.as_str() != Some("ok") {
                out.insert(k.clone(), v.clone());
            }
        }
        Ok(out)
    }

    /// `Pipeline._resume_step`: the owner answered an approval this step was waiting for.
    async fn resume_step(
        &self,
        w: &Active,
        st: &mut RunState,
        s: &Value,
        resume: &Resume,
        token: &CancelToken,
    ) -> Result<Value, Fail> {
        let status = str_of(get(&resume.result, "status"));
        if status != "done" {
            let text = str_of(get(&resume.result, "text"));
            return step_err(match status.as_str() {
                "rejected" => "the owner rejected the action".to_owned(),
                "expired" => "no answer in time; not done".to_owned(),
                "failed" => format!("the approved action failed: {}", chars_head(&text, 300)),
                other => format!("the action ended as {other}"),
            });
        }
        let outcome = obj(vec![
            ("text", get(&resume.result, "text").clone()),
            ("approved", Value::Bool(true)),
        ]);
        let id = field_str(s, "id");
        let pending = st
            .pending_mut()
            .shift_remove(&py::key(&id))
            .and_then(take_dict);
        if field_str(s, "type") == "script"
            && let Some(p) = pending
        {
            let mut done = list_of(get(&p, "done"));
            done.push(outcome);
            let rest = list_of(get(&p, "actions"));
            for (k, a) in rest.iter().enumerate() {
                let Value::Dict(ad) = a else {
                    return Err(PyError::new("AttributeError", "not a dict").into());
                };
                let op = str_of(get(ad, "op"));
                let args = if has(ad, "args") {
                    get(ad, "args").clone()
                } else {
                    Value::Dict(Dict::new())
                };
                match self
                    .action(w, st, &id, &op, &args, Some(done.len()), token)
                    .await
                {
                    Ok(r) => done.push(Value::Dict(r)),
                    Err(Fail::Parked(approval, text)) => {
                        let again = obj(vec![
                            ("out", get(&p, "out").clone()),
                            ("actions", Value::List(rest[k + 1..].to_vec())),
                            ("done", Value::List(done.clone())),
                        ]);
                        st.pending_mut().insert(py::key(&id), again);
                        return Err(Fail::Parked(approval, text));
                    }
                    Err(e) => return Err(e),
                }
            }
            let mut out = match get(&p, "out") {
                Value::Dict(d) => d.clone(),
                _ => Dict::new(),
            };
            set(&mut out, "action_results", Value::List(done));
            return Ok(Value::Dict(out));
        }
        Ok(outcome)
    }
}
