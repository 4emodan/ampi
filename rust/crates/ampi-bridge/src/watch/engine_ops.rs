//! The rest of `WatchEngine` (`src/assistant_bridge/watch/engine.py`): manual runs and retries, the editable copy of a
//! watcher (`draft_files`), tests, proposals, the builder and the status files.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use channel::ConvKey;
use pyjson::{Dict, DumpOptions, Value};
use watch_spec::Files;
use watch_spec::pat::Pat;
use watch_spec::py::{self, get, has, obj, str_of, truthy};

use super::engine::{
    Active, Engine, LOG, RunState, chars_head, ctx_get, get_value, iso_now, lock, now, req,
    summary_of, sv,
};
use super::failure::{BUILDS_PER_DAY, TESTS_PER_DAY, kept_error};
use super::{PyError, b64, triggers};
use crate::registry::{Caller, Tag};
use crate::runner::Turn;
use crate::watchdb::{FINAL, RunUpdate};

/// `BUILDER_TOOLS`.
const BUILDER_TOOLS: [&str; 4] = ["Read", "Glob", "Grep", "Bash(watchers:*)"];
/// `BUILDER_GUIDE` (`watch/BUILDER.md`): read when the bridge is built (the guide is part of the repository).
const BUILDER_GUIDE: &str = include_str!("../../../../../src/assistant_bridge/watch/BUILDER.md");

static RUN_LIB: Pat = Pat::new(r#"run\s*=\s*"lib/([a-z][a-z0-9_]{0,40})(?:\.py)?""#);

fn spec_err(text: impl Into<String>) -> watch_spec::Error {
    watch_spec::Error::spec(text)
}

fn io_crash(e: &std::io::Error) -> watch_spec::Error {
    watch_spec::Error::crash("OSError", e.to_string())
}

fn is_link(p: &Path) -> bool {
    std::fs::symlink_metadata(p).is_ok_and(|m| m.file_type().is_symlink())
}

/// `rglob("*")`: every descendant, the links themselves but nothing behind them.
fn rglob(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(read) = std::fs::read_dir(dir) else {
        return;
    };
    for e in read.flatten() {
        let p = e.path();
        out.push(p.clone());
        if std::fs::symlink_metadata(&p).is_ok_and(|m| m.is_dir()) {
            rglob(&p, out);
        }
    }
}

impl Engine {
    // --- manual runs, retries, tests --------------------------------------------------------------------

    /// `manual(name, by, owner)`: `owner`: the owner tapped Run themselves (`/watchers`); only then `item.owner` is
    /// true (e.g. the DM watcher then checks even in quiet hours).
    ///
    /// # Errors
    /// What Python's database call raises.
    pub fn manual(&self, name: &str, by: &str, owner: bool) -> Result<String, PyError> {
        let w = self.watcher(name);
        if w.is_none_or(|w| w.status() != "active") {
            return Ok(format!("{name} isn't an active watcher."));
        }
        let item = obj(vec![
            ("manual", Value::Bool(true)),
            ("owner", Value::Bool(owner)),
            ("by", sv(by)),
            ("time", sv(&iso_now())),
        ]);
        self.db
            .enqueue(
                &self.profile,
                name,
                "manual",
                "manual",
                &[item],
                60.0,
                false,
            )
            .map_err(|e| PyError::new("StoreError", e.to_string()))?;
        if let Some(wt) = lock(&self.st).tasks.get(name) {
            wt.wake.notify_one();
        }
        Ok(format!("Queued a run of {name}."))
    }

    /// `retry(run_id)`.
    ///
    /// # Errors
    /// What Python's database call raises.
    pub fn retry(&self, run_id: &str) -> Result<String, PyError> {
        let store = |e: crate::error::StoreError| PyError::new("StoreError", e.to_string());
        let run = self.db.run(run_id).map_err(store)?;
        let Some(run) = run.filter(|r| r.profile == self.profile && r.item_id.is_some()) else {
            return Ok("No such run.".to_owned());
        };
        if !["failed", "maybe", "cancelled"].contains(&run.status.as_str()) {
            return Ok(format!(
                "Run {run_id} ended as {}; only failed runs can be retried.",
                run.status
            ));
        }
        let item_id = run.item_id.unwrap_or_default();
        self.db.disown(item_id).map_err(store)?; // a retry asked for in chat isn't the owner's own tap
        self.db.requeue(item_id).map_err(store)?;
        if let Some(wt) = lock(&self.st).tasks.get(&run.name) {
            wt.wake.notify_one();
        }
        Ok(format!("Queued {} again with the same item.", run.name))
    }

    /// `draft_files(name)`: the editable copy in the workspace, plus the lib scripts it uses, as a snapshot.
    ///
    /// # Errors
    /// `SpecError` (a bad name, a link, a missing `watcher.toml`, a bad path) or the `OSError` of a read.
    pub fn draft_files(&self, name: &str) -> Result<Files, watch_spec::Error> {
        if !watch_spec::consts::NAME_RE.is_full(name).unwrap_or(false) {
            return Err(spec_err("bad watcher name"));
        }
        let base = self.workspace.join("watchers");
        let root = base.join(name);
        // No links anywhere on the way: a linked folder or file could pull in something outside the watcher.
        for p in [
            base.clone(),
            root.clone(),
            root.join("watcher.toml"),
            root.join("scripts"),
            root.join("prompts"),
            root.join("templates"),
            base.join("lib"),
        ] {
            if is_link(&p) {
                let shown = p.strip_prefix(&self.workspace).unwrap_or(&p).display();
                return Err(spec_err(format!(
                    "{shown} is a link; use plain files and folders"
                )));
            }
        }
        if !root.join("watcher.toml").is_file() {
            return Err(spec_err(format!(
                "watchers/{name}/watcher.toml doesn't exist"
            )));
        }
        let toml = std::fs::read(root.join("watcher.toml")).map_err(|e| io_crash(&e))?;
        let mut files = Files::new();
        files.insert("watcher.toml".to_owned(), toml.clone());
        for sub in ["scripts", "prompts", "templates"] {
            let d = root.join(sub);
            if !d.is_dir() {
                continue;
            }
            let mut all: Vec<PathBuf> = Vec::new();
            rglob(&d, &mut all);
            all.sort();
            for f in all {
                let rel = f.strip_prefix(&root).unwrap_or(&f).to_path_buf();
                let parent_link = rel
                    .ancestors()
                    .skip(1)
                    .filter(|q| !q.as_os_str().is_empty())
                    .any(|q| is_link(&root.join(q)));
                if is_link(&f) || parent_link {
                    return Err(spec_err(format!(
                        "{} is a link; use plain files",
                        rel.display()
                    )));
                }
                if f.is_file() {
                    let posix = rel
                        .components()
                        .map(|c| c.as_os_str().to_string_lossy().into_owned())
                        .collect::<Vec<_>>()
                        .join("/");
                    watch_spec::check_path(&posix)?;
                    let data = std::fs::read(&f).map_err(|e| io_crash(&e))?;
                    files.insert(posix, data);
                }
            }
        }
        // The lib scripts it uses, copied in (the snapshot keeps them, so lib changes never touch approved watchers).
        let text = String::from_utf8_lossy(&toml).into_owned();
        for m in RUN_LIB.finditer(&text)? {
            let Some(stem) = m.group(1) else { continue };
            let lib = self
                .workspace
                .join("watchers")
                .join("lib")
                .join(format!("{stem}.py"));
            if lib.is_file() && !is_link(&lib) {
                let data = std::fs::read(&lib).map_err(|e| io_crash(&e))?;
                files.insert(format!("lib/{stem}.py"), data);
            }
        }
        Ok(files)
    }

    /// `sample_items(t, n)`: recent items of a trigger, for a test.
    pub async fn sample_items(&self, t: &Value, n: usize) -> Vec<Value> {
        let kind = str_of(get_value(t, "type"));
        let outcome: Result<Option<Vec<Value>>, String> = async {
            if kind == "gmail.new" {
                let limit = i64::try_from(n).unwrap_or(0);
                let ids_reply = self
                    .tools(
                        req(vec![
                            ("cmd", sv("run")),
                            (
                                "ops",
                                Value::List(vec![obj(vec![
                                    ("op", sv("gmail.ids")),
                                    (
                                        "args",
                                        obj(vec![
                                            ("query", get_value(t, "query").clone()),
                                            ("limit", Value::int(limit)),
                                        ]),
                                    ),
                                ])]),
                            ),
                        ]),
                        300.0,
                    )
                    .await;
                let ids = if has(&ids_reply, "ids") {
                    get(&ids_reply, "ids").clone()
                } else {
                    Value::List(Vec::new())
                };
                if truthy(get_value(t, "batch")) {
                    let show = self
                        .tools(
                            req(vec![
                                ("cmd", sv("run")),
                                (
                                    "ops",
                                    Value::List(vec![obj(vec![
                                        ("op", sv("gmail.show")),
                                        ("args", obj(vec![("ids", ids.clone())])),
                                    ])]),
                                ),
                            ]),
                            300.0,
                        )
                        .await;
                    let count = match &ids {
                        Value::List(l) => l.len(),
                        _ => 0,
                    };
                    let text = if has(&show, "text") {
                        get(&show, "text").clone()
                    } else {
                        sv("")
                    };
                    return Ok(Some(vec![obj(vec![
                        ("ids", ids),
                        ("count", Value::int(i64::try_from(count).unwrap_or(0))),
                        ("text", text),
                    ])]));
                }
                let meta = self
                    .tools(
                        req(vec![
                            ("cmd", sv("run")),
                            (
                                "ops",
                                Value::List(vec![obj(vec![
                                    ("op", sv("gmail.meta")),
                                    ("args", obj(vec![("ids", ids)])),
                                ])]),
                            ),
                        ]),
                        300.0,
                    )
                    .await;
                let items = match get(&meta, "items") {
                    Value::List(l) => l.clone(),
                    _ => Vec::new(),
                };
                return Ok(Some(items.into_iter().take(n).collect()));
            }
            if [
                "todoist.new",
                "youtube.new",
                "threads.reply",
                "instagram.comment",
                "telegram.new",
                "web.change",
            ]
            .contains(&kind.as_str())
            {
                let state = obj(vec![
                    ("seen", Value::List(Vec::new())),
                    ("channels", Value::List(Vec::new())),
                    ("last_id", Value::int(0)),
                    ("hash", sv("")),
                    ("lines", Value::List(Vec::new())),
                ]);
                let askers = super::engine::Askers(self.arc());
                let at = super::pydt::Dt::utc(now()).map_err(|e| e.message)?;
                let (items, _) = triggers::poll(
                    t,
                    Some(&state),
                    &askers,
                    &askers,
                    &askers,
                    &self.timezone(),
                    &at,
                )
                .await
                .map_err(|e| e.message)?;
                return Ok(Some(items.into_iter().take(n).collect()));
            }
            Ok(None)
        }
        .await;
        match outcome {
            Ok(Some(items)) => items,
            Err(e) => vec![obj(vec![("_sample_error", sv(&chars_head(&e, 300)))])],
            Ok(None) => {
                if kind == "time.at" {
                    let z = now().to_zoned(jiff::tz::TimeZone::UTC);
                    let slot = format!(
                        "{} {:04}-{:02}-{:02} {:02}:{:02}",
                        [
                            "Monday",
                            "Tuesday",
                            "Wednesday",
                            "Thursday",
                            "Friday",
                            "Saturday",
                            "Sunday"
                        ][usize::try_from(z.weekday().to_monday_zero_offset()).unwrap_or(0)],
                        z.year(),
                        z.month(),
                        z.day(),
                        z.hour(),
                        z.minute()
                    );
                    return vec![obj(vec![
                        ("slot", sv(&slot)),
                        ("timezone", sv(&self.timezone())),
                        ("time", sv(&iso_now())),
                    ])];
                }
                vec![obj(vec![
                    ("time", sv(&iso_now())),
                    ("manual", Value::Bool(kind == "manual")),
                ])]
            }
        }
    }

    /// `test(name, n)`: a dry run on recent items. The report.
    ///
    /// # Errors
    /// `SpecError` for the files; a crash of the run.
    pub async fn test(&self, name: &str, n: usize) -> Result<String, watch_spec::Error> {
        let today = iso_now()[..10].to_owned();
        {
            let mut st = lock(&self.st);
            if st.test_count.0 == today && st.test_count.1 >= TESTS_PER_DAY {
                return Ok(format!(
                    "{TESTS_PER_DAY} watcher tests today is the limit (they use AI calls); try again tomorrow."
                ));
            }
            let used = if st.test_count.0 == today {
                st.test_count.1
            } else {
                0
            };
            st.test_count = (today, used + 1);
        }
        let files = self.draft_files(name)?;
        let spec = watch_spec::parse(&files, Some(name))?;
        let risk = watch_spec::risk(&watch_spec::manifest(&spec)?)?
            .0
            .to_owned();
        let w = Arc::new(Active {
            profile: self.profile.clone(),
            spec,
            mode: "ask".to_owned(),
            risk,
            status: std::sync::Mutex::new("draft".to_owned()),
            request: String::new(),
        });
        let first = w.spec.triggers.first().cloned().unwrap_or(Value::Null);
        let mut items = self.sample_items(&first, n).await;
        if items.is_empty() {
            items = vec![Value::Dict(Dict::new())];
        }
        let current = self.watcher(name);
        let mut shared = super::engine::OrdMap::new();
        let mut lines = vec![format!(
            "Test of {name} (version {}) on {} recent item(s); nothing was changed and no messages were sent:",
            chars_head(&w.spec.hash, 12),
            items.len()
        )];
        let crash = |s: super::pipeline::Stop| match s {
            super::pipeline::Stop::Cancelled => watch_spec::Error::crash("CancelledError", ""),
            super::pipeline::Stop::Crash(m) => watch_spec::Error::crash("RuntimeError", m),
        };
        for (k, item) in items.iter().enumerate() {
            let k = k + 1;
            let trigger = str_of(get_value(&first, "type"));
            let run_id = self
                .db
                .start_run(&self.profile, name, &w.spec.hash, None, &trigger, true)
                .map_err(|e| watch_spec::Error::crash("StoreError", e.to_string()))?;
            let space = if current.is_some() {
                None
            } else {
                Some(shared.clone())
            };
            let mut st: RunState = self
                .new_state(&w, &run_id, item.clone(), &trigger, true, space)
                .await
                .map_err(crash)?;
            let status = self.execute(&w, &mut st, 0, None).await.map_err(crash)?;
            if current.is_none() {
                // (Python passes one `{}` to every item: what a script saves is seen by the next one)
                shared = st.space.clone();
            }
            let error = kept_error(w.spec.social(), &ctx_get(&st.ctx, "error"))
                .map_err(|e| watch_spec::Error::crash("TypeError", e.message))?;
            let _ = self.db.update_run(
                &run_id,
                &RunUpdate {
                    status: Some(if FINAL.contains(&status.as_str()) {
                        status.clone()
                    } else {
                        "ok".to_owned()
                    }),
                    steps_done: Some(i64::try_from(st.log.len()).unwrap_or(0)),
                    llm_calls: Some(st.llm_calls),
                    error: Some(match &error {
                        Value::Null => None,
                        other => Some(str_of(other)),
                    }),
                    summary: Some(Some(summary_of(&st))),
                    ..RunUpdate::default()
                },
            );
            self.write_run_file(&w, &st, &status);
            let described = triggers::describe_item(item);
            let shown = if described.is_empty() {
                chars_head(
                    &pyjson::dumps(item, &DumpOptions::no_ascii()).unwrap_or_default(),
                    120,
                )
            } else {
                described
            };
            lines.push(format!("\n\u{2014} item {k}: {shown}"));
            for e in &st.log {
                let err = get_value(e, "error");
                let detail = if truthy(err) {
                    str_of(err)
                } else {
                    let out = get_value(e, "output");
                    if truthy(out) {
                        str_of(out)
                    } else {
                        String::new()
                    }
                };
                lines.push(format!(
                    "  {} [{}] {}",
                    str_of(get_value(e, "id")),
                    str_of(get_value(e, "status")),
                    chars_head(&detail, 300)
                ));
            }
            for p in &st.previews {
                lines.push(format!("  \u{25B8} {}", chars_head(p, 1500)));
            }
            let e = ctx_get(&st.ctx, "error");
            lines.push(format!(
                "  \u{2192} {status}{}",
                if truthy(&e) {
                    format!(": {}", str_of(&e))
                } else {
                    String::new()
                }
            ));
        }
        let report = lines.join("\n");
        lock(&self.st)
            .last_test
            .insert(name.to_owned(), (w.spec.hash.clone(), report.clone()));
        Ok(report)
    }

    // --- proposing --------------------------------------------------------------------------------------

    /// `propose(name, here)`: sends the owner the approval request for the files in `watchers/NAME/`.
    ///
    /// # Errors
    /// `SpecError` for the files; a crash of the test run.
    pub async fn propose(&self, name: &str, here: bool) -> Result<String, watch_spec::Error> {
        let store =
            |e: crate::error::StoreError| watch_spec::Error::crash("StoreError", e.to_string());
        let Some(b) = self.db.builder(&self.profile, name).map_err(store)? else {
            return Ok("Only a watcher started with `watchers build` can be proposed.".to_owned());
        };
        let thread = b.conv.native().1;
        if here && thread == 0 {
            return Ok("Not proposed: this build was asked for in the main chat, not in a topic; leave out --here (its messages come to the main chat).".to_owned());
        }
        let files = self.draft_files(name)?;
        let spec = watch_spec::parse(&files, Some(name))?;
        let tested = lock(&self.st).last_test.get(name).cloned();
        let tested = match tested {
            Some(t) if t.0 == spec.hash => t,
            _ => {
                self.test(name, 3).await?;
                lock(&self.st)
                    .last_test
                    .get(name)
                    .cloned()
                    .unwrap_or_default()
            }
        };
        let mut sent = Dict::new();
        for (p, d) in &files {
            sent.insert(py::key(p), sv(&b64::encode(d)));
        }
        let mut payload = req(vec![
            ("cmd", sv("watch.propose")),
            ("name", sv(name)),
            ("files", Value::Dict(sent)),
            ("request", sv(&b.request)),
            ("requester", sv(&b.requester)),
            ("test_text", sv(&chars_head(&tested.1, 6000))),
        ]);
        if here {
            py::set(&mut payload, "deliver", Value::int(thread));
        }
        let resp = self.tools(payload, 120.0).await;
        if !truthy(get(&resp, "ok")) {
            return Ok(format!("Not proposed: {}", str_of(get(&resp, "error"))));
        }
        Ok(format!(
            "Proposed {name} (version {}, risk {}). The owner got the request with buttons (#{}). Tell them briefly what it does; don't propose again unless they ask for changes.",
            chars_head(&spec.hash, 12),
            str_of(get(&resp, "risk")),
            str_of(get(&resp, "approval"))
        ))
    }

    // --- the builder -------------------------------------------------------------------------------------

    /// `start_build(name, text, caller, change)`: starts the builder for a watcher; the text to tell the caller.
    pub fn start_build(&self, name: &str, text: &str, caller: &Caller, change: bool) -> String {
        if !watch_spec::consts::NAME_RE.is_full(name).unwrap_or(false) {
            return "The name must be lowercase letters, digits, - or _ (up to 40).".to_owned();
        }
        // The checks and the start are one step (Python has no await between them): two requests at once cannot
        // both pass. Nothing below awaits.
        let _gate = lock(&self.build_gate);
        if lock(&self.st).builds.values().any(|t| !t.is_finished()) {
            return "The builder is already working on another watcher; one at a time. Wait for its report.".to_owned();
        }
        let today = iso_now()[..10].to_owned();
        {
            let st = lock(&self.st);
            if st.build_count.0 == today && st.build_count.1 >= BUILDS_PER_DAY {
                return format!(
                    "{BUILDS_PER_DAY} watcher builds today is the limit; try again tomorrow."
                );
            }
        }
        let Tag::Chat {
            chat_id,
            thread_id,
            words,
            ..
        } = &caller.tag
        else {
            return "Watchers can only be built from the owner's private chat.".to_owned();
        };
        let (chat_id, thread_id, owner_text) = (*chat_id, *thread_id, words.clone());
        let existing = match self.db.builder(&self.profile, name) {
            Ok(b) => b,
            Err(e) => return format!("Not started: {e}"),
        };
        let known = self.watcher(name).is_some();
        if change && existing.is_none() && !known {
            return format!("There is no watcher {name} to change.");
        }
        if !change && (existing.is_some() || known) {
            return format!("{name} exists already; use `watchers build {name} --change \"...\"`.");
        }
        let conv = ConvKey::from_native(chat_id, thread_id);
        let saved = match &existing {
            None => {
                let Ok(id) = super::engine::new_uuid() else {
                    return "Not started: no randomness".to_owned();
                };
                let requester = format!(
                    "you in chat ({})",
                    if thread_id != 0 {
                        format!("topic {thread_id}")
                    } else {
                        "main chat".to_owned()
                    }
                );
                self.db.set_builder(
                    &self.profile,
                    name,
                    &id,
                    &chars_head(&owner_text, 4000),
                    &requester,
                    &conv,
                )
            }
            Some(b) => self.db.set_builder(
                &self.profile,
                name,
                &b.session_id,
                &b.request,
                &b.requester,
                &conv,
            ),
        };
        if let Err(e) = saved {
            return format!("Not started: {e}");
        }
        let _ = std::fs::create_dir_all(self.workspace.join("watchers").join(name));
        {
            let mut st = lock(&self.st);
            let used = if st.build_count.0 == today {
                st.build_count.1
            } else {
                0
            };
            st.build_count = (today, used + 1);
        }
        let me = self.arc();
        let (n, t, o) = (name.to_owned(), text.to_owned(), owner_text);
        let handle = tokio::spawn(async move {
            me.build(&n, &t, &o, change, chat_id, thread_id).await;
        });
        lock(&self.st).builds.insert(name.to_owned(), handle);
        "The watcher builder (Opus) is working on {NAME}. It reports back here and then the owner gets the proposal with buttons. Nothing runs before the owner approves.".replace("{NAME}", name)
    }

    async fn build(
        &self,
        name: &str,
        text: &str,
        owner_text: &str,
        change: bool,
        chat_id: i64,
        thread_id: i64,
    ) {
        let Ok(Some(b)) = self.db.builder(&self.profile, name) else {
            return;
        };
        let lib = self.lib_catalog();
        let mut tools: Vec<String> = BUILDER_TOOLS.iter().map(|t| (*t).to_owned()).collect();
        tools.push(format!("Edit(./watchers/{name}/**)"));
        tools.push(format!("Write(./watchers/{name}/**)"));
        let prompt = if change {
            format!(
                "The owner wants a change to the watcher `{name}`.\nTheir words: {owner_text}\nAmpi's summary: {text}\n\nUpdate the files in watchers/{name}/, validate, test, propose."
            )
        } else {
            format!(
                "Build the watcher `{name}`.\nThe owner's request (their own words): {owner_text}\nAmpi's summary of what they want: {text}\n\nWrite the files in watchers/{name}/, then run `watchers validate {name}`, `watchers test {name}` and `watchers propose {name}`."
            )
        };
        let system = BUILDER_GUIDE
            .replace("{LIB_CATALOG}", &lib)
            .replace("{NAME}", name);
        let mut turn = Turn::new(&prompt, self.workspace.clone(), &b.session_id);
        turn.started = b.started != 0;
        turn.model = Some("opus".to_owned());
        turn.allowed_tools = tools;
        turn.append_system_prompt = Some(system);
        turn.tag = Tag::Builder {
            profile: self.profile.clone(),
            name: name.to_owned(),
        };
        turn.watchers_edit = true;
        let key = ConvKey::from_native(chat_id, thread_id);
        match self.bot.runner().run_turn(&turn, &self.closing).await {
            Ok(result) => {
                if result.ok || !result.text.is_empty() {
                    let _ = self.db.builder_started(&self.profile, name);
                }
                let said = result.text.trim();
                let reply = if said.is_empty() {
                    result
                        .error
                        .clone()
                        .filter(|e| !e.is_empty())
                        .unwrap_or_else(|| "no answer".to_owned())
                } else {
                    said.to_owned()
                };
                let prefix = format!(
                    "\u{1F6E0} Watcher builder{}",
                    if result.ok { "" } else { " (failed)" }
                );
                let _ = self
                    .bot
                    .send_watch_text(
                        &key,
                        &format!("{prefix} \u{b7} {name}\n\n{reply}"),
                        true,
                        true,
                        false,
                    )
                    .await;
            }
            Err(crate::runner::RunError::Cancelled) => {}
            Err(e) => {
                log::error!(target: LOG, "[{}] builder for {name} failed\n{e}", self.profile);
                let _ = self
                    .bot
                    .send_watch_text(
                        &key,
                        &format!("\u{1F6E0} Watcher builder \u{b7} {name} failed: {e}"),
                        false,
                        true,
                        false,
                    )
                    .await;
            }
        }
    }

    /// `_lib_catalog`: the shared helper scripts and what their docstrings say.
    #[must_use]
    pub fn lib_catalog(&self) -> String {
        let d = self.workspace.join("watchers").join("lib");
        let mut files: Vec<PathBuf> = std::fs::read_dir(&d)
            .map(|r| {
                r.flatten()
                    .map(|e| e.path())
                    .filter(|p| p.extension().is_some_and(|x| x == "py"))
                    .collect()
            })
            .unwrap_or_default();
        files.sort();
        let out: Vec<String> = files
            .iter()
            .map(|f| {
                let text = std::fs::read(f)
                    .map(|b| String::from_utf8_lossy(&b).into_owned())
                    .unwrap_or_default();
                let parts: Vec<&str> = text.split("\"\"\"").collect();
                let doc = if parts.len() > 2 {
                    pytext::strs::strip(parts[1]).to_owned()
                } else {
                    "(no description)".to_owned()
                };
                let stem = f
                    .file_stem()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                format!("### lib/{stem}\n{doc}")
            })
            .collect();
        if out.is_empty() {
            "(no shared helpers installed)".to_owned()
        } else {
            out.join("\n\n")
        }
    }

    // --- status files -------------------------------------------------------------------------------------

    /// `write_status`: `watchers/INDEX.md` and each watcher's `STATUS.md`.
    pub async fn write_status(&self) {
        let resp = self
            .tools(req(vec![("cmd", sv("watch.list"))]), 300.0)
            .await;
        if !truthy(get(&resp, "ok")) {
            return;
        }
        let root = self.workspace.join("watchers");
        let _ = std::fs::create_dir_all(&root);
        let mut lines = vec![
            "# Watchers".to_owned(),
            String::new(),
            "Generated by the bridge; don't edit. Details: `watchers show <name>`.".to_owned(),
            String::new(),
        ];
        let mut infos: Vec<Dict> = match get(&resp, "watchers") {
            Value::List(l) => l
                .iter()
                .filter_map(|v| match v {
                    Value::Dict(d) => Some(d.clone()),
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        };
        let name_of = |d: &Dict| {
            if has(d, "name") {
                str_of(get(d, "name"))
            } else {
                String::new()
            }
        };
        infos.sort_by(|a, b| {
            let ka = (str_of(get(a, "status")) != "active", name_of(a));
            let kb = (str_of(get(b, "status")) != "active", name_of(b));
            ka.cmp(&kb)
        });
        for info in &infos {
            let name = if has(info, "name") {
                str_of(get(info, "name"))
            } else {
                "?".to_owned()
            };
            let w = self.watcher(&name);
            let today = self
                .db
                .today(&self.profile, &name)
                .unwrap_or(crate::watchdb::Today {
                    runs: 0,
                    llm: 0,
                    actions: 0,
                    failed: 0,
                });
            let risk = if has(info, "risk") {
                str_of(get(info, "risk"))
            } else {
                String::new()
            };
            let icon = watch_spec::consts::risk_icon(&risk).unwrap_or("");
            let when = w
                .as_ref()
                .map(|w| {
                    w.spec
                        .triggers
                        .iter()
                        .map(|t| watch_spec::trigger_text(t).unwrap_or_default())
                        .collect::<Vec<_>>()
                        .join("; ")
                })
                .unwrap_or_default();
            lines.push(format!(
                "- **{name}** {icon} {} \u{b7} {} \u{b7} {when} \u{b7} today {} runs, {} failed \u{2014} {}",
                str_of(get(info, "status")),
                str_of(get(info, "mode")),
                today.runs,
                today.failed,
                if has(info, "description") { str_of(get(info, "description")) } else { String::new() }
            ));
            if watch_spec::consts::NAME_RE.is_full(&name).unwrap_or(false) {
                let d = root.join(&name);
                if d.is_dir() {
                    self.write_watcher_status(&d, info, w.as_deref());
                }
            }
        }
        if let Err(e) = std::fs::write(root.join("INDEX.md"), lines.join("\n") + "\n") {
            log::warn!(target: LOG, "couldn't write watchers/INDEX.md: {e}");
        }
    }

    fn write_watcher_status(&self, d: &Path, info: &Dict, w: Option<&Active>) {
        let name = str_of(get(info, "name"));
        let or = |k: &str, default: &str| {
            if has(info, k) {
                str_of(get(info, k))
            } else {
                default.to_owned()
            }
        };
        let mut lines = vec![
            format!("# {name}"),
            String::new(),
            "Generated by the bridge; don't edit.".to_owned(),
            String::new(),
            format!(
                "- Status: {} ({}), risk {}",
                str_of(get(info, "status")),
                str_of(get(info, "mode")),
                str_of(get(info, "risk"))
            ),
            format!(
                "- Approved version: {} on {}",
                chars_head(&or("hash", ""), 12),
                or("approved", "?")
            ),
            format!("- Original request: {}", or("request", "")),
        ];
        if let Ok(files) = self.draft_files(&name) {
            let draft = watch_spec::snapshot_hash(&files);
            if !matches!(get(info, "hash"), Value::Str(h) if h.as_str() == Some(draft.as_str())) {
                lines.push(
                    "- \u{26A0} The files here differ from the approved version (not running until approved)."
                        .to_owned(),
                );
            }
        }
        if let Some(w) = w {
            lines.push(String::new());
            if let Ok(entries) = watch_spec::manifest(&w.spec)
                && let Ok(text) = watch_spec::describe(&w.spec, &entries)
            {
                lines.push(text);
            }
        }
        lines.push(String::new());
        lines.push("## Recent runs".to_owned());
        lines.push(String::new());
        for r in self.db.runs(&self.profile, &name, 10).unwrap_or_default() {
            let line = format!(
                "- {} {} [{}] {}",
                r.started,
                r.id,
                r.status,
                r.summary.clone().unwrap_or_default()
            );
            lines.push(chars_head(&line, 300));
        }
        let _ = std::fs::write(d.join("STATUS.md"), lines.join("\n") + "\n");
    }

    /// `mark_dirty`.
    pub fn mark_dirty(&self) {
        lock(&self.st).status_dirty = true;
    }
}
