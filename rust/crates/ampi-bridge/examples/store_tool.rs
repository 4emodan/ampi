//! A small driver for the cross-language checks in `tests/vectors/test_store_rust.py` (not part of the bridge).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]
//!
//! ```text
//! store_tool replay DIR      write the bridge part of make_sample_dbs.write() into DIR/bridge.sqlite3
//! store_tool read DIR        print the bridge part of make_sample_dbs.readers() as JSON
//! store_tool open DB         open the file as Store and WatchDb (this is the ALTER path) and exit
//! store_tool insert-run DB   record one run, print its id
//! store_tool insert-item DB  enqueue one watcher item, print its id
//! ```

use std::path::Path;
use std::process::ExitCode;
use std::sync::Arc;

use ampi_bridge::StoreError;
use ampi_bridge::store::{RunRecord, Store};
use ampi_bridge::watchdb::{RunUpdate, WatchDb};
use channel::{ConvKey, MessageId};
use channel_telegram::ids::TelegramColumns;
use jiff::{SignedDuration, Timestamp};
use pyjson::{Dict, DumpOptions, PyStr, Value};

const PROFILE: &str = "main";
const WATCHER: &str = "pascal-school-mail";
const SOCIAL_TEXT: &str = "A comment from a stranger \u{2014} do not quote me \u{1F600}";

fn key(chat: i64, thread: i64) -> ConvKey {
    ConvKey::from_native(chat, thread)
}

fn json(text: &str) -> Value {
    pyjson::loads(text).expect("json literal")
}

fn obj(pairs: Vec<(&str, Value)>) -> Value {
    let mut d = Dict::new();
    for (k, v) in pairs {
        d.insert(PyStr::from(k), v);
    }
    Value::Dict(d)
}

fn opt(x: Option<&str>) -> Value {
    x.map_or(Value::Null, Value::str)
}

fn optint(x: Option<i64>) -> Value {
    x.map_or(Value::Null, Value::int)
}

#[allow(clippy::too_many_lines)]
fn replay(dir: &Path) -> Result<(), StoreError> {
    let path = dir.join("bridge.sqlite3");
    let codec = Arc::new(TelegramColumns);
    let s = Store::open(&path, codec.clone())?;
    let c1 = s.get_or_create(
        PROFILE,
        &key(1, 0),
        Some("Home \u{2014} caf\u{e9} \u{1F600}"),
    )?;
    s.mark_started(PROFILE, &key(1, 0), &c1.session_id)?;
    s.set_model(PROFILE, &key(1, 0), Some("sonnet"))?;
    let conv = s
        .get_conversation(PROFILE, &key(1, 0))?
        .expect("conversation");
    let skills = json("{\"calendar\": \"v2\", \"t\u{e4}g\": \"\u{1F600}\"}");
    let Value::Dict(ref skills) = skills else {
        unreachable!()
    };
    s.set_skills(&conv, skills)?;
    let c2 = s.get_or_create(PROFILE, &key(1, 5), None)?;
    s.set_social(PROFILE, &key(1, 5))?;
    s.get_or_create(PROFILE, &key(-100_123, 9), None)?;
    let run = |started_at, ok, cost_usd, duration_ms, error, prompt| RunRecord {
        started_at,
        ok,
        cost_usd,
        duration_ms,
        error,
        prompt,
    };
    s.record_run(
        &c1,
        &run(
            "2026-12-07T10:00:00+00:00",
            true,
            Some(0.0123),
            Some(1500),
            None,
            "hello \u{e9}",
        ),
    )?;
    let long = "x".repeat(300);
    s.record_run(
        &c1,
        &run(
            "2026-12-07T10:05:00+00:00",
            false,
            None,
            None,
            Some("boom \u{1F4A5}"),
            &long,
        ),
    )?;
    s.record_run(
        &c2,
        &run(
            "2026-12-07T10:06:00+00:00",
            true,
            Some(0.5),
            Some(10),
            None,
            "",
        ),
    )?;
    // watch_state: the bridge only reads it (S9b); the row is written as Python's json.dumps writes it
    let state = json(
        "{\"last\": \"2026-12-06\", \"n\": 3, \"t\u{e4}g\": [\"\u{e9}\", null, 1.5], \"b\": true}",
    );
    let text = pyjson::dumps(&state, &DumpOptions::default())?;
    s.with_connection(|c| {
        c.execute(
            "INSERT OR REPLACE INTO watch_state (profile, name, state) VALUES (?, ?, ?)",
            (PROFILE, "daily", text),
        )?;
        Ok(())
    })?;
    s.set_setting(PROFILE, "persona", Some("dry \u{2014} brief \u{1F600}"))?;
    s.set_setting(PROFILE, "model", Some("opus"))?;
    s.set_setting(PROFILE, "gone", Some("x"))?;
    s.set_setting(PROFILE, "gone", None)?;
    s.set_offset(PROFILE, 4242)?;
    s.add_owner_message(PROFILE, &key(1, 0), &MessageId::from_native(10), 500)?;
    s.add_owner_message(PROFILE, &key(1, 0), &MessageId::from_native(11), 500)?;
    s.add_social_message(
        &key(1, 0),
        Some(&MessageId::from_native(100)),
        Some(SOCIAL_TEXT),
    )?;
    s.add_social_message(&key(1, 0), None, Some("short"))?;
    drop(s);

    let w = WatchDb::open(&path, codec)?;
    w.set_trigger_state(
        PROFILE,
        WATCHER,
        "ident-1",
        &json("{\"seen\": [\"m1\", \"m2\"], \"cursor\": \"caf\u{e9}\", \"n\": 2}"),
    )?;
    w.set_trigger_state(PROFILE, WATCHER, "ident-2", &json("{\"empty\": {}}"))?;
    w.enqueue(
        PROFILE,
        WATCHER,
        "ident-1",
        "gmail.new",
        &[
            json("{\"id\": \"m1\", \"subject\": \"Gr\u{fc}\u{df}e \u{1F600}\", \"owner\": true, \"n\": 1.0}"),
            json("{\"id\": \"m2\", \"subject\": \"second\"}"),
        ],
        60.0,
        false,
    )?;
    w.enqueue(
        PROFILE,
        WATCHER,
        "ident-1",
        "gmail.new",
        &[json("{\"id\": \"m3\", \"subject\": \"\u{fc}ber\"}")],
        60.0,
        true,
    )?;
    let nxt = w.next_item(PROFILE, WATCHER)?.expect("an item");
    let run_id = w.start_run(
        PROFILE,
        WATCHER,
        &"a".repeat(64),
        Some(nxt.id),
        "gmail.new",
        false,
    )?;
    w.set_item(nxt.id, "running", Some(&run_id))?;
    w.update_run(
        &run_id,
        &RunUpdate {
            status: Some("ok".into()),
            steps_done: Some(3),
            llm_calls: Some(1),
            actions: Some(0),
            summary: Some(Some("done \u{2014} \u{1F600}".into())),
            ..RunUpdate::default()
        },
    )?;
    let r2 = w.start_run(PROFILE, WATCHER, &"b".repeat(64), None, "manual", true)?;
    w.update_run(
        &r2,
        &RunUpdate {
            status: Some("failed".into()),
            error: Some(Some("step 2 failed".into())),
            ..RunUpdate::default()
        },
    )?;
    let until = Timestamp::now()
        .checked_add(SignedDuration::from_hours(1))
        .expect("an hour from now");
    w.park(
        &r2,
        PROFILE,
        WATCHER,
        2,
        7,
        &json("{\"steps\": {\"mail\": {\"text\": \"caf\u{e9}\"}}, \"n\": 1}"),
        until,
    )?;
    w.set_builder(
        PROFILE,
        "new-watcher",
        "11111111-2222-3333-4444-555555555555",
        "watch my mail \u{e9}",
        "owner",
        &key(1, 5),
    )?;
    w.builder_started(PROFILE, "new-watcher")?;
    Ok(())
}

#[allow(clippy::too_many_lines)]
fn read(dir: &Path) -> Result<Value, StoreError> {
    let path = dir.join("bridge.sqlite3");
    let codec = Arc::new(TelegramColumns);
    let s = Store::open(&path, codec.clone())?;
    let w = WatchDb::open(&path, codec)?;
    let mut out = Dict::new();
    let mut put = |k: &str, v: Value| {
        out.insert(PyStr::from(k), v);
    };
    for (chat, thread) in [(1, 0), (1, 5), (-100_123, 9)] {
        let v = match s.get_conversation(PROFILE, &key(chat, thread))? {
            None => Value::Null,
            Some(c) => obj(vec![
                ("profile", Value::str(&c.profile)),
                ("chat_id", Value::int(chat)),
                ("thread_id", Value::int(thread)),
                ("started", Value::Bool(c.started)),
                ("title", opt(c.title.as_deref())),
                ("model", opt(c.model.as_deref())),
                ("social", Value::Bool(c.social)),
                ("skills", s.skills(&c)?.map_or(Value::Null, Value::Dict)),
            ]),
        };
        put(&format!("bridge.conversation.{chat}/{thread}"), v);
    }
    let mut stats = Dict::new();
    for (chat, thread) in [(1, 0), (1, 5)] {
        let st = s.run_stats(PROFILE, &key(chat, thread))?;
        stats.insert(
            PyStr::from(format!("{chat}/{thread}").as_str()),
            obj(vec![
                ("runs", Value::int(st.runs)),
                ("failed", Value::int(st.failed)),
                ("cost_usd", Value::Float(st.cost_usd)),
            ]),
        );
    }
    put("bridge.run_stats", Value::Dict(stats));
    put(
        "bridge.watch_state",
        s.get_watch_state(PROFILE, "daily")?.unwrap_or(Value::Null),
    );
    let mut settings = Dict::new();
    for (k, v) in s.settings(PROFILE, "")? {
        settings.insert(PyStr::from(k.as_str()), Value::str(&v));
    }
    put("bridge.settings", Value::Dict(settings));
    put("bridge.offset", optint(s.get_offset(PROFILE)?));
    let mut owner = Vec::new();
    for m in [10, 11, 12] {
        owner.push(Value::Bool(s.is_owner_message(
            PROFILE,
            &key(1, 0),
            &MessageId::from_native(m),
        )?));
    }
    put("bridge.owner_message", Value::List(owner));
    let mut social = Vec::new();
    for t in [
        SOCIAL_TEXT.to_owned(),
        format!("{SOCIAL_TEXT} changed"),
        "short".to_owned(),
    ] {
        social.push(Value::Bool(s.is_social_text(Some(&t))?));
    }
    put("bridge.social_text", Value::List(social));
    let mut sm = Vec::new();
    for m in [100, 101] {
        sm.push(Value::Bool(s.is_social_message(
            &key(1, 0),
            Some(&MessageId::from_native(m)),
        )?));
    }
    put("bridge.social_message", Value::List(sm));
    put(
        "bridge.trigger_state",
        w.trigger_state(PROFILE, WATCHER, "ident-1")?
            .unwrap_or(Value::Null),
    );
    put(
        "bridge.item",
        w.item(1)?.map_or(Value::Null, |i| {
            obj(vec![
                ("profile", Value::str(&i.profile)),
                ("name", Value::str(&i.name)),
                ("ident", Value::str(&i.ident)),
                ("trigger", Value::str(&i.trigger)),
                ("item", i.item.clone()),
                ("status", Value::str(&i.status)),
                ("attempts", Value::int(i.attempts)),
            ])
        }),
    );
    put(
        "bridge.item2",
        w.item(2)?.map_or(Value::Null, |i| {
            obj(vec![
                ("status", Value::str(&i.status)),
                ("item", i.item.clone()),
                ("run_id", opt(i.run_id.as_deref())),
            ])
        }),
    );
    let runs = w
        .runs(PROFILE, WATCHER, 20)?
        .iter()
        .map(|r| {
            obj(vec![
                ("hash", Value::str(&r.hash)),
                ("trigger", Value::str(&r.trigger)),
                ("status", Value::str(&r.status)),
                ("steps_done", optint(r.steps_done)),
                ("llm_calls", optint(r.llm_calls)),
                ("actions", optint(r.actions)),
                ("error", opt(r.error.as_deref())),
                ("summary", opt(r.summary.as_deref())),
                ("test", optint(r.test)),
                ("item_id", optint(r.item_id)),
            ])
        })
        .collect();
    put("bridge.runs", Value::List(runs));
    let parked = w
        .parked()?
        .iter()
        .map(|p| {
            obj(vec![
                ("profile", Value::str(&p.profile)),
                ("name", Value::str(&p.name)),
                ("step", Value::int(p.step)),
                ("approval", Value::int(p.approval)),
                ("ctx", p.ctx.clone()),
            ])
        })
        .collect();
    put("bridge.parked", Value::List(parked));
    put(
        "bridge.builder",
        w.builder(PROFILE, "new-watcher")?.map_or(Value::Null, |b| {
            let (chat, thread) = b.conv.native();
            obj(vec![
                ("session_id", Value::str(&b.session_id)),
                ("started", Value::int(b.started)),
                ("request", Value::str(&b.request)),
                ("requester", Value::str(&b.requester)),
                ("chat_id", Value::int(chat)),
                ("thread_id", Value::int(thread)),
            ])
        }),
    );
    Ok(Value::Dict(out))
}

fn run() -> Result<(), StoreError> {
    let args: Vec<String> = std::env::args().collect();
    let [_, cmd, arg] = args.as_slice() else {
        eprintln!("usage: store_tool replay|read DIR | open|insert-run|insert-item DB");
        std::process::exit(2);
    };
    let path = Path::new(arg);
    let codec = Arc::new(TelegramColumns);
    match cmd.as_str() {
        "replay" => replay(path)?,
        "read" => println!("{}", pyjson::dumps(&read(path)?, &DumpOptions::default())?),
        "open" => {
            Store::open(path, codec.clone())?;
            WatchDb::open(path, codec)?;
        }
        "insert-run" => {
            let s = Store::open(path, codec)?;
            let c = s.get_or_create(PROFILE, &key(1, 0), None)?;
            s.record_run(
                &c,
                &RunRecord {
                    started_at: "t",
                    ok: true,
                    cost_usd: None,
                    duration_ms: None,
                    error: None,
                    prompt: "",
                },
            )?;
            println!(
                "{}",
                s.with_connection(|c| Ok(
                    c.query_row("SELECT max(id) FROM runs", [], |r| r.get::<_, i64>(0))?
                ))?
            );
        }
        "insert-item" => {
            let w = WatchDb::open(path, codec)?;
            w.enqueue(PROFILE, WATCHER, "i", "x", &[json("{}")], 60.0, false)?;
            println!(
                "{}",
                w.with_connection(|c| Ok(c.query_row(
                    "SELECT max(id) FROM wt_items",
                    [],
                    |r| r.get::<_, i64>(0)
                )?))?
            );
        }
        other => {
            eprintln!("unknown command {other}");
            std::process::exit(2);
        }
    }
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("store_tool: {e}");
            ExitCode::FAILURE
        }
    }
}
