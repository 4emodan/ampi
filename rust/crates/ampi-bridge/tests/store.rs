//! The store and the watcher database, in Rust only (the cross-language checks are driven from `tests/vectors`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use ampi_bridge::clock::{FixedClock, iso};
use ampi_bridge::store::{ProfileOffsets, RunRecord, Store, text_hash, text_hash_py};
use ampi_bridge::watchdb::{RunUpdate, WatchDb};
use channel::{ConvKey, MessageId};
use channel_telegram::channel::OffsetStore;
use channel_telegram::ids::TelegramColumns;
use jiff::Timestamp;
use pyjson::{PyStr, Value};

fn dir() -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-store-rs-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(&p).unwrap();
    p
}

fn codec() -> Arc<TelegramColumns> {
    Arc::new(TelegramColumns)
}

fn store(path: &Path) -> Store {
    Store::open(path, codec()).unwrap()
}

fn key(chat: i64, thread: i64) -> ConvKey {
    ConvKey::from_native(chat, thread)
}

fn t(s: &str) -> Timestamp {
    s.parse().unwrap()
}

#[test]
fn the_ddl_is_python_s_text() {
    let doc = pyjson::loads(
        &std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../tests/vectors/store_ddl.json"),
        )
        .unwrap(),
    )
    .unwrap();
    let Value::Dict(ref d) = doc else { panic!() };
    let text = |k: &str| match d.get(&PyStr::from(k)) {
        Some(Value::Str(s)) => s.to_string_lossy().into_owned(),
        _ => panic!("{k}"),
    };
    assert_eq!(ampi_bridge::store::SCHEMA, text("store"));
    assert_eq!(ampi_bridge::watchdb::SCHEMA, text("watch"));
}

#[test]
fn pragmas_are_explicit() {
    let d = dir();
    let s = store(&d.join("sub/dir/bridge.sqlite3"));
    s.with_connection(|c| {
        let fk: i64 = c.query_row("PRAGMA foreign_keys", [], |r| r.get(0))?;
        let jm: String = c.query_row("PRAGMA journal_mode", [], |r| r.get(0))?;
        let bt: i64 = c.query_row("PRAGMA busy_timeout", [], |r| r.get(0))?;
        assert_eq!((fk, jm.as_str(), bt), (0, "delete", 5000));
        Ok(())
    })
    .unwrap();
    assert!(
        d.join("sub/dir/bridge.sqlite3").exists(),
        "the parent directories are made"
    );
}

#[test]
fn conversations_follow_the_python_flow() {
    let d = dir();
    let clock = Arc::new(FixedClock::new(t("2026-12-07T10:00:00.9Z")));
    let s = Store::open_with_clock(&d.join("b.sqlite3"), codec(), clock.clone()).unwrap();
    assert!(s.get_conversation("main", &key(1, 0)).unwrap().is_none());
    let c = s.get_or_create("main", &key(1, 0), Some("Home")).unwrap();
    assert_eq!(
        (c.started, c.social, c.title.as_deref(), c.model.clone()),
        (false, false, Some("Home"), None)
    );
    assert_eq!(c.session_id.len(), 36);
    // get_or_create does not touch an existing row
    assert_eq!(
        s.get_or_create("main", &key(1, 0), Some("Other")).unwrap(),
        c
    );
    s.mark_started("main", &key(1, 0), &c.session_id).unwrap();
    s.mark_started("main", &key(1, 0), "not-the-session")
        .unwrap();
    s.set_model("main", &key(1, 0), Some("opus")).unwrap();
    s.set_social("main", &key(1, 0)).unwrap();
    let c2 = s.get_conversation("main", &key(1, 0)).unwrap().unwrap();
    assert!(c2.started && c2.social && c2.model.as_deref() == Some("opus"));
    let mut skills = pyjson::Dict::new();
    skills.insert(PyStr::from("t\u{e4}g"), Value::str("v2"));
    s.set_skills(&c2, &skills).unwrap();
    assert_eq!(s.skills(&c2).unwrap(), Some(skills.clone()));
    let raw: String = s
        .with_connection(|c| Ok(c.query_row("SELECT skills FROM conversations", [], |r| r.get(0))?))
        .unwrap();
    assert_eq!(raw, "{\"t\\u00e4g\": \"v2\"}", "json.dumps text");
    // reset: a new session, started and social and skills cleared, title and model kept
    let r = s.reset_session("main", &key(1, 0)).unwrap();
    assert_ne!(r.session_id, c.session_id);
    assert!(
        !r.started
            && !r.social
            && r.title.as_deref() == Some("Home")
            && r.model.as_deref() == Some("opus")
    );
    assert_eq!(s.skills(&r).unwrap(), None);
    // set_model creates the conversation
    s.set_model("main", &key(2, 3), None).unwrap();
    assert!(s.get_conversation("main", &key(2, 3)).unwrap().is_some());
    // negative chat and thread ids
    s.get_or_create("main", &key(-100123, 9), None).unwrap();
    assert_eq!(
        s.get_conversation("main", &key(-100123, 9))
            .unwrap()
            .unwrap()
            .key
            .native(),
        (-100123, 9)
    );
    let created: String = s
        .with_connection(|c| {
            Ok(c.query_row(
                "SELECT created_at FROM conversations WHERE chat_id=1",
                [],
                |r| r.get(0),
            )?)
        })
        .unwrap();
    assert_eq!(created, "2026-12-07T10:00:00+00:00");
}

#[test]
fn skills_that_are_not_an_object_read_as_none() {
    let d = dir();
    let s = store(&d.join("b.sqlite3"));
    let c = s.get_or_create("main", &key(1, 0), None).unwrap();
    for text in ["[1]", "not json", "", "5"] {
        s.with_connection(|c| Ok(c.execute("UPDATE conversations SET skills=?", [text])?))
            .unwrap();
        assert_eq!(s.skills(&c).unwrap(), None, "{text:?}");
    }
}

#[test]
fn runs_and_their_stats() {
    let d = dir();
    let s = store(&d.join("b.sqlite3"));
    let c = s.get_or_create("main", &key(1, 0), None).unwrap();
    let none = s.run_stats("main", &key(1, 0)).unwrap();
    assert_eq!((none.runs, none.failed, none.cost_usd), (0, 0, 0.0));
    let long = "x".repeat(300);
    let ok = RunRecord {
        started_at: "2026-12-07T10:00:00+00:00",
        ok: true,
        cost_usd: Some(0.25),
        duration_ms: Some(10),
        error: None,
        prompt: "hello \u{e9}",
    };
    s.record_run(&c, &ok).unwrap();
    s.record_run(
        &c,
        &RunRecord {
            ok: false,
            cost_usd: None,
            error: Some("boom"),
            prompt: &long,
            ..ok.clone()
        },
    )
    .unwrap();
    let st = s.run_stats("main", &key(1, 0)).unwrap();
    assert_eq!((st.runs, st.failed, st.cost_usd), (2, 1, 0.25));
    let (preview, ids): (String, String) = s
        .with_connection(|c| {
            Ok((
                c.query_row("SELECT prompt_preview FROM runs WHERE id=2", [], |r| {
                    r.get(0)
                })?,
                c.query_row("SELECT group_concat(id) FROM runs", [], |r| r.get(0))?,
            ))
        })
        .unwrap();
    assert_eq!(preview.len(), 200);
    assert_eq!(ids, "1,2");
}

#[test]
fn settings_offsets_and_moves() {
    let d = dir();
    let s = Arc::new(store(&d.join("b.sqlite3")));
    assert_eq!(s.get_setting("main", "persona").unwrap(), None);
    s.set_setting("main", "persona", Some("dry")).unwrap();
    s.set_setting("main", "persona", Some("brief")).unwrap();
    assert_eq!(
        s.get_setting("main", "persona").unwrap().as_deref(),
        Some("brief")
    );
    s.set_setting("main", "protected:-5:*", Some("1")).unwrap();
    s.set_setting("main", "protected:-5:7", Some("2")).unwrap();
    s.set_setting("main", "protected:-6:7", Some("3")).unwrap();
    assert_eq!(s.settings("main", "protected:-5:").unwrap().len(), 2);
    assert_eq!(s.settings("main", "").unwrap().len(), 4);
    assert_eq!(s.settings("other", "").unwrap().len(), 0);
    s.move_settings("main", "protected:-5:", "protected:-100:")
        .unwrap();
    assert_eq!(
        s.get_setting("main", "protected:-100:*")
            .unwrap()
            .as_deref(),
        Some("1")
    );
    assert_eq!(
        s.get_setting("main", "protected:-100:7")
            .unwrap()
            .as_deref(),
        Some("2")
    );
    assert_eq!(s.get_setting("main", "protected:-5:7").unwrap(), None);
    s.set_setting("main", "persona", None).unwrap();
    assert_eq!(s.get_setting("main", "persona").unwrap(), None);

    let offsets = ProfileOffsets::new(Arc::clone(&s), "main");
    assert_eq!(offsets.get(), None);
    offsets.set(4242).unwrap();
    offsets.set(4243).unwrap();
    assert_eq!(offsets.get(), Some(4243));
    assert_eq!(s.get_offset("main").unwrap(), Some(4243));
    assert_eq!(s.get_offset("other").unwrap(), None);
}

#[test]
fn owner_and_social_messages() {
    let d = dir();
    let s = store(&d.join("b.sqlite3"));
    let k = key(1, 0);
    for i in 1..=7 {
        s.add_owner_message("main", &k, &MessageId::from_native(i), 5)
            .unwrap();
    }
    for i in 1..=2 {
        assert!(
            !s.is_owner_message("main", &k, &MessageId::from_native(i))
                .unwrap(),
            "{i} was pruned"
        );
    }
    for i in 3..=7 {
        assert!(
            s.is_owner_message("main", &k, &MessageId::from_native(i))
                .unwrap()
        );
    }
    // another thread keeps its own window
    s.add_owner_message("main", &key(1, 5), &MessageId::from_native(1), 5)
        .unwrap();
    assert!(
        s.is_owner_message("main", &key(1, 5), &MessageId::from_native(1))
            .unwrap()
    );

    let text = "A comment from a stranger \u{2014} do not quote me";
    s.add_social_message(&k, Some(&MessageId::from_native(100)), Some(text))
        .unwrap();
    s.add_social_message(&k, None, Some("short")).unwrap();
    assert!(s.is_social_text(Some(text)).unwrap());
    assert!(
        s.is_social_text(Some(&format!("  {text}\u{3000}")))
            .unwrap(),
        "whitespace is collapsed"
    );
    assert!(!s.is_social_text(Some(&format!("{text} changed"))).unwrap());
    assert!(!s.is_social_text(Some("short")).unwrap());
    assert!(!s.is_social_text(None).unwrap());
    assert!(
        s.is_social_message(&k, Some(&MessageId::from_native(100)))
            .unwrap()
    );
    assert!(
        !s.is_social_message(&k, Some(&MessageId::from_native(101)))
            .unwrap()
    );
    assert!(!s.is_social_message(&k, None).unwrap());
}

#[test]
fn text_hash_is_python_s() {
    // hashlib.sha256(" ".join("a  b\n c".split()).encode()).hexdigest()
    assert_eq!(text_hash("a  b\n c"), text_hash("a b c"));
    let lone = PyStr::from("ab \u{e9}");
    assert_eq!(text_hash_py(&lone), text_hash("ab \u{e9}"));
    let mut with_surrogate = PyStr::new();
    with_surrogate.push_str("x ");
    assert!(with_surrogate.push_code_point(0xD800));
    assert_eq!(
        text_hash_py(&with_surrogate),
        text_hash("x ?"),
        "encode('utf-8', 'replace')"
    );
}

#[test]
fn an_old_database_gets_its_columns() {
    let d = dir();
    let p = d.join("old.sqlite3");
    {
        let c = rusqlite::Connection::open(&p).unwrap();
        c.execute_batch(
            "CREATE TABLE conversations (profile TEXT NOT NULL, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL DEFAULT 0, \
             session_id TEXT NOT NULL, started INTEGER NOT NULL DEFAULT 0, title TEXT, model TEXT, created_at TEXT NOT NULL, \
             updated_at TEXT NOT NULL, PRIMARY KEY (profile, chat_id, thread_id));\
             INSERT INTO conversations VALUES ('main', 1, 0, 's', 1, NULL, NULL, 'a', 'b');",
        )
        .unwrap();
    }
    let s = store(&p);
    let c = s.get_conversation("main", &key(1, 0)).unwrap().unwrap();
    assert!(c.started && !c.social);
    assert_eq!(s.skills(&c).unwrap(), None);
    // opening again changes nothing and does not fail on the existing columns
    drop(s);
    let _ = store(&p);
}

#[test]
fn watch_state_is_read_only_and_json() {
    let d = dir();
    let s = store(&d.join("b.sqlite3"));
    assert!(s.get_watch_state("main", "daily").unwrap().is_none());
    s.with_connection(|c| {
        Ok(c.execute(
            "INSERT INTO watch_state VALUES ('main', 'daily', '{\"n\": 3, \"big\": 123456789012345678901234567890}')",
            [],
        )?)
    })
    .unwrap();
    let v = s.get_watch_state("main", "daily").unwrap().unwrap();
    assert_eq!(
        pyjson::dumps(&v, &pyjson::DumpOptions::default()).unwrap(),
        r#"{"n": 3, "big": 123456789012345678901234567890}"#
    );
    s.with_connection(|c| Ok(c.execute("UPDATE watch_state SET state='nope'", [])?))
        .unwrap();
    assert!(s.get_watch_state("main", "daily").is_err());
}

fn json(text: &str) -> Value {
    pyjson::loads(text).unwrap()
}

#[test]
fn the_queue() {
    let d = dir();
    let clock = Arc::new(FixedClock::new(t("2026-12-07T10:00:00Z")));
    let w = WatchDb::open_with_clock(&d.join("b.sqlite3"), codec(), clock.clone()).unwrap();
    assert_eq!(
        w.enqueue("main", "w", "i", "gmail.new", &[], 60.0, false)
            .unwrap(),
        0
    );
    let items = [
        json(r#"{"id": "m1", "subject": "Grüße 😀", "owner": true}"#),
        json(r#"{"id": "m2"}"#),
    ];
    assert_eq!(
        w.enqueue("main", "w", "i", "gmail.new", &items, 60.0, false)
            .unwrap(),
        2
    );
    let raw: String = w
        .with_connection(|c| {
            Ok(c.query_row("SELECT item FROM wt_items WHERE id=1", [], |r| r.get(0))?)
        })
        .unwrap();
    assert_eq!(
        raw, "{\"id\": \"m1\", \"subject\": \"Gr\u{fc}\u{df}e \u{1f600}\", \"owner\": true}",
        "ensure_ascii=False"
    );
    let expires: String = w
        .with_connection(|c| {
            Ok(c.query_row("SELECT expires FROM wt_items WHERE id=1", [], |r| r.get(0))?)
        })
        .unwrap();
    assert_eq!(expires, "2026-12-07T11:00:00+00:00");
    assert_eq!(w.busy_count("main", "w").unwrap(), 2);
    // latest_only expires the pending ones and keeps the newest of the new
    assert_eq!(
        w.enqueue(
            "main",
            "w",
            "i",
            "gmail.new",
            &[json(r#"{"id": "m3"}"#), json(r#"{"id": "m4"}"#)],
            60.0,
            true
        )
        .unwrap(),
        1
    );
    assert_eq!(w.queued_count("main", "w").unwrap(), 1);
    let n = w.next_item("main", "w").unwrap().unwrap();
    assert_eq!((n.id, n.status.as_str()), (3, "queued"));
    assert_eq!(n.item, json(r#"{"id": "m4"}"#));
    w.set_item(n.id, "running", Some("run-1")).unwrap();
    w.set_item(n.id, "parked", None).unwrap();
    assert_eq!(
        w.item(n.id).unwrap().unwrap().run_id.as_deref(),
        Some("run-1"),
        "COALESCE keeps the run"
    );
    assert_eq!(w.recover().unwrap().len(), 0);
    w.set_item(n.id, "running", None).unwrap();
    assert_eq!(w.recover().unwrap()[0].item, r#"{"id": "m4"}"#);
    // a retry: queued again, one attempt more, not before
    w.retry_item(n.id, t("2026-12-07T10:05:00Z")).unwrap();
    assert!(w.next_item("main", "w").unwrap().is_none(), "not before");
    clock.set(t("2026-12-07T10:06:00Z"));
    let again = w.next_item("main", "w").unwrap().unwrap();
    assert_eq!(
        (again.attempts, again.not_before.as_deref()),
        (1, Some("2026-12-07T10:05:00+00:00"))
    );
    // expiry
    clock.set(t("2026-12-07T12:00:01Z"));
    assert!(w.next_item("main", "w").unwrap().is_none());
    assert_eq!(w.item(again.id).unwrap().unwrap().status, "expired");
    // requeue: queued, no not_before, an hour to live
    w.requeue(again.id).unwrap();
    let q = w.item(again.id).unwrap().unwrap();
    assert_eq!(
        (q.status.as_str(), q.not_before, q.expires.as_str()),
        ("queued", None, "2026-12-07T13:00:01+00:00")
    );
    // disown only touches an item with a truthy owner
    w.disown(1).unwrap();
    assert_eq!(
        w.item(1).unwrap().unwrap().item,
        json(r#"{"id": "m1", "subject": "Grüße 😀", "owner": false}"#)
    );
    let raw: String = w
        .with_connection(|c| {
            Ok(c.query_row("SELECT item FROM wt_items WHERE id=1", [], |r| r.get(0))?)
        })
        .unwrap();
    assert!(raw.ends_with(r#""owner": false}"#) && raw.contains("\u{1f600}"));
    w.disown(2).unwrap();
    assert_eq!(w.item(2).unwrap().unwrap().item, json(r#"{"id": "m2"}"#));
    w.disown(99).unwrap();
}

#[test]
fn runs_parking_and_builders() {
    let d = dir();
    let clock = Arc::new(FixedClock::new(t("2026-12-07T10:15:30.5Z")));
    let w = WatchDb::open_with_clock(&d.join("b.sqlite3"), codec(), clock.clone()).unwrap();
    let id = w
        .start_run("main", "w", &"a".repeat(64), None, "gmail.new", false)
        .unwrap();
    assert!(id.starts_with("20261207-101530-") && id.len() == 22, "{id}");
    let r = w.run(&id).unwrap().unwrap();
    assert_eq!(
        (r.status.as_str(), r.started.as_str(), r.test, r.steps_done),
        ("running", "2026-12-07T10:15:30+00:00", Some(0), Some(0))
    );
    w.update_run(&id, &RunUpdate::default()).unwrap();
    w.update_run(
        &id,
        &RunUpdate {
            actions: Some(2),
            ..RunUpdate::default()
        },
    )
    .unwrap();
    assert!(w.run(&id).unwrap().unwrap().ended.is_none());
    clock.set(t("2026-12-07T10:16:00Z"));
    w.update_run(
        &id,
        &RunUpdate {
            status: Some("ok".into()),
            steps_done: Some(3),
            summary: Some(Some("done".into())),
            ..RunUpdate::default()
        },
    )
    .unwrap();
    let r = w.run(&id).unwrap().unwrap();
    assert_eq!(
        (
            r.ended.as_deref(),
            r.steps_done,
            r.actions,
            r.summary.as_deref()
        ),
        (
            Some("2026-12-07T10:16:00+00:00"),
            Some(3),
            Some(2),
            Some("done")
        )
    );
    // an explicit ended wins; an explicit None error writes NULL
    w.update_run(
        &id,
        &RunUpdate {
            status: Some("failed".into()),
            ended: Some(Some("X".into())),
            error: Some(Some("e".into())),
            ..RunUpdate::default()
        },
    )
    .unwrap();
    w.update_run(
        &id,
        &RunUpdate {
            error: Some(None),
            ..RunUpdate::default()
        },
    )
    .unwrap();
    let r = w.run(&id).unwrap().unwrap();
    assert_eq!((r.ended.as_deref(), r.error), (Some("X"), None));
    // a non-final status leaves ended alone
    w.update_run(
        &id,
        &RunUpdate {
            status: Some("running".into()),
            ..RunUpdate::default()
        },
    )
    .unwrap();
    assert_eq!(w.run(&id).unwrap().unwrap().ended.as_deref(), Some("X"));

    let t1 = w
        .start_run("main", "w", "h", Some(5), "manual", true)
        .unwrap();
    assert_eq!(w.run(&t1).unwrap().unwrap().test, Some(1));
    let today = w.today("main", "w").unwrap();
    assert_eq!(
        (today.runs, today.failed),
        (1, 0),
        "test runs are left out; the first run is running now"
    );
    clock.set(t("2026-12-08T00:00:00Z"));
    assert_eq!(w.today("main", "w").unwrap().runs, 0, "a new day");
    assert_eq!(w.runs("main", "w", 20).unwrap().len(), 2);
    assert_eq!(w.runs("main", "w", 1).unwrap().len(), 1);

    // failed_streak
    let w2 = WatchDb::open_with_clock(&d.join("s.sqlite3"), codec(), clock.clone()).unwrap();
    for (i, st) in ["ok", "failed", "retrying", "failed"].iter().enumerate() {
        clock.set(t(&format!("2026-12-08T01:0{i}:00Z")));
        let r = w2.start_run("main", "w", "h", None, "x", false).unwrap();
        w2.update_run(
            &r,
            &RunUpdate {
                status: Some((*st).into()),
                ..RunUpdate::default()
            },
        )
        .unwrap();
    }
    assert_eq!(
        w2.failed_streak("main", "w", None, false).unwrap(),
        2,
        "retries are not in the list"
    );
    assert_eq!(w2.failed_streak("main", "w", None, true).unwrap(), 3);
    assert_eq!(
        w2.failed_streak("main", "w", Some("2026-12-08T01:03:00+00:00"), true)
            .unwrap(),
        1
    );

    // parking
    let ctx = json(r#"{"steps": {"mail": {"text": "café"}}, "n": 1}"#);
    w.park(&id, "main", "w", 2, 7, &ctx, t("2026-12-08T11:00:00Z"))
        .unwrap();
    w.park(&id, "main", "w", 3, 7, &ctx, t("2026-12-08T11:00:00Z"))
        .unwrap();
    let p = w.parked().unwrap();
    assert_eq!(
        (p.len(), p[0].step, p[0].until.as_str()),
        (1, 3, "2026-12-08T11:00:00+00:00")
    );
    assert_eq!(p[0].ctx, ctx);
    w.unpark(&id).unwrap();
    assert!(w.parked().unwrap().is_empty());

    // builders: a second set only moves the chat
    assert!(w.builder("main", "new").unwrap().is_none());
    w.set_builder("main", "new", "sess", "watch my mail", "owner", &key(1, 5))
        .unwrap();
    w.set_builder("main", "new", "other", "other", "other", &key(-9, 6))
        .unwrap();
    w.builder_started("main", "new").unwrap();
    let b = w.builder("main", "new").unwrap().unwrap();
    assert_eq!(
        (
            b.session_id.as_str(),
            b.request.as_str(),
            b.started,
            b.conv.native()
        ),
        ("sess", "watch my mail", 1, (-9, 6))
    );
}

#[test]
fn prune_keeps_what_python_keeps() {
    let d = dir();
    let clock = Arc::new(FixedClock::new(t("2026-12-07T10:00:00Z")));
    let w = WatchDb::open_with_clock(&d.join("b.sqlite3"), codec(), clock.clone()).unwrap();
    w.enqueue("main", "w", "i", "x", &[json("{}")], 60.0, false)
        .unwrap();
    w.enqueue("main", "w", "i", "x", &[json("{}")], 60.0, false)
        .unwrap();
    w.set_item(1, "done", None).unwrap();
    let old = w.start_run("main", "w", "h", None, "x", false).unwrap();
    clock.set(t("2027-12-09T10:00:00Z"));
    let fresh = w.start_run("main", "w", "h", None, "x", false).unwrap();
    w.prune(365).unwrap();
    assert!(w.run(&old).unwrap().is_none() && w.run(&fresh).unwrap().is_some());
    assert!(
        w.item(1).unwrap().is_none(),
        "a finished item over 30 days old"
    );
    assert!(w.item(2).unwrap().is_some(), "a queued item stays");
}

#[test]
fn autoincrement_never_reuses_an_id() {
    let d = dir();
    let p = d.join("b.sqlite3");
    let s = store(&p);
    let w = WatchDb::open(&p, codec()).unwrap();
    let c = s.get_or_create("main", &key(1, 0), None).unwrap();
    let rec = RunRecord {
        started_at: "x",
        ok: true,
        cost_usd: None,
        duration_ms: None,
        error: None,
        prompt: "",
    };
    s.record_run(&c, &rec).unwrap();
    s.record_run(&c, &rec).unwrap();
    s.with_connection(|c| Ok(c.execute("DELETE FROM runs", [])?))
        .unwrap();
    s.record_run(&c, &rec).unwrap();
    let id: i64 = s
        .with_connection(|c| Ok(c.query_row("SELECT id FROM runs", [], |r| r.get(0))?))
        .unwrap();
    assert_eq!(id, 3);
    w.enqueue("main", "w", "i", "x", &[json("{}")], 1.0, false)
        .unwrap();
    w.with_connection(|c| Ok(c.execute("DELETE FROM wt_items", [])?))
        .unwrap();
    w.enqueue("main", "w", "i", "x", &[json("{}")], 1.0, false)
        .unwrap();
    assert_eq!(w.next_item("main", "w").unwrap().unwrap().id, 2);
    assert_eq!(iso(t("2026-12-07T10:00:00Z")), "2026-12-07T10:00:00+00:00");
}

#[test]
fn two_connections_to_one_file_do_not_block_each_other_between_calls() {
    let d = dir();
    let p = d.join("b.sqlite3");
    let s = Arc::new(store(&p));
    let w = Arc::new(WatchDb::open(&p, codec()).unwrap());
    let threads: Vec<_> = (0..4)
        .map(|i| {
            let (s, w) = (Arc::clone(&s), Arc::clone(&w));
            std::thread::spawn(move || {
                for n in 0..25 {
                    s.set_setting("main", &format!("k{i}-{n}"), Some("v"))
                        .unwrap();
                    w.set_trigger_state("main", "w", &format!("{i}-{n}"), &json("{}"))
                        .unwrap();
                }
            })
        })
        .collect();
    for t in threads {
        t.join().unwrap();
    }
    assert_eq!(s.settings("main", "k").unwrap().len(), 100);
}
