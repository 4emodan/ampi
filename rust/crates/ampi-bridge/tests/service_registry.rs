//! The run registry (`Control.caller_of`, `who`) and the `on_spawn` / `on_exit` wiring of `main.py` against a fake
//! tools socket: `runs.register` (with `topic`), `runs.unregister`, the builder exception, `NotRegistered`, and the
//! Python error texts of `services.ask`.
#![allow(
    clippy::unwrap_used,
    clippy::expect_used,
    clippy::indexing_slicing,
    clippy::too_many_lines
)]

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use ampi_bridge::registry::{Registry, Tag, WhoKind};
use ampi_bridge::runner::{HookError, RunHooks, Topic};
use ampi_bridge::service_client::ToolsHooks;
use ampi_bridge::services::ServiceError;
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;

/// `services::ask` with the request given as `serde_json` (the cases below are written that way).
async fn ask(
    path: impl AsRef<std::path::Path>,
    payload: &serde_json::Value,
    timeout: Duration,
) -> Result<pyjson::Dict, ServiceError> {
    let payload = pyjson::loads(&payload.to_string()).unwrap();
    ampi_bridge::services::ask(path.as_ref(), &payload, timeout).await
}
fn scratch() -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-svc-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(&p).unwrap();
    p
}

/// A tools daemon that records requests and answers each with `reply` (raw bytes; the line is closed after it).
fn serve(path: &Path, reply: &'static str) -> Arc<Mutex<Vec<Value>>> {
    let seen = Arc::new(Mutex::new(Vec::new()));
    let listener = UnixListener::bind(path).unwrap();
    let log = seen.clone();
    tokio::spawn(async move {
        loop {
            let Ok((stream, _)) = listener.accept().await else {
                return;
            };
            let log = log.clone();
            tokio::spawn(async move {
                let (r, mut w) = stream.into_split();
                let mut line = String::new();
                BufReader::new(r).read_line(&mut line).await.unwrap();
                log.lock()
                    .unwrap()
                    .push(serde_json::from_str(&line).unwrap());
                w.write_all(reply.as_bytes()).await.unwrap();
            });
        }
    });
    seen
}

fn chat() -> Tag {
    Tag::Chat {
        profile: "main".into(),
        chat_id: 111,
        thread_id: 0,
        words: "hi".into(),
    }
}

#[test]
fn the_registry_finds_a_run_through_its_parents_and_says_who_it_is() {
    let r = Registry::new();
    let me = i64::from(std::process::id());
    let parent = i64::from(std::os::unix::process::parent_id());
    assert!(r.caller_of(me).is_none());
    r.on_spawn(parent, "private", chat(), true);
    let caller = r
        .caller_of(me)
        .expect("the test process is a descendant of the registered pid");
    assert_eq!((caller.origin.as_str(), caller.limited), ("private", true));
    let who = Registry::who(Some(&caller)).unwrap();
    assert_eq!(
        (who.kind, who.profile.as_str(), who.name),
        (WhoKind::Private, "main", None)
    );
    r.on_exit(parent);
    assert!(r.caller_of(me).is_none());
    assert!(Registry::who(None).is_none());
    // pids 1 and below are never looked up
    assert!(r.caller_of(1).is_none() && r.caller_of(0).is_none() && r.caller_of(-1).is_none());
}

#[test]
fn who_follows_origin_and_tag() {
    let r = Registry::new();
    let social = Tag::Social {
        profile: "p".into(),
    };
    r.on_spawn(10, "forwarded:social", social.clone(), false);
    r.on_spawn(11, "private", social, false); // a social tag from another origin is nobody
    r.on_spawn(12, "forwarded:private", chat(), false); // a forwarded chat message is nobody
    r.on_spawn(13, "private", Tag::None, false);
    let root = Path::new("/nonexistent");
    let who = |pid| Registry::who(r.caller_of_in(root, pid).as_ref());
    assert_eq!(who(10).map(|w| w.kind), Some(WhoKind::Social));
    assert!(who(11).is_none() && who(12).is_none() && who(13).is_none());
}

#[test]
fn the_parent_walk_reads_proc_stat_and_stops_after_64_hops() {
    let dir = scratch();
    for (pid, ppid) in [(100, 99), (99, 98), (98, 1)] {
        std::fs::create_dir_all(dir.join(pid.to_string())).unwrap();
        // a name with ") " and a space in it: the last ")" counts
        std::fs::write(
            dir.join(pid.to_string()).join("stat"),
            format!("{pid} (a) b c) S {ppid} 0 0\n"),
        )
        .unwrap();
    }
    let r = Registry::new();
    r.on_spawn(98, "private", Tag::None, false);
    assert_eq!(
        r.caller_of_in(&dir, 100).map(|c| c.origin),
        Some("private".to_owned())
    );
    // a chain longer than 64 parents is not followed to the end
    let long = scratch();
    for pid in 1000..1100 {
        std::fs::create_dir_all(long.join(pid.to_string())).unwrap();
        std::fs::write(
            long.join(pid.to_string()).join("stat"),
            format!("{pid} (x) S {} 0\n", pid - 1),
        )
        .unwrap();
    }
    let r = Registry::new();
    r.on_spawn(1000, "private", Tag::None, false); // 99 hops from 1099
    assert!(r.caller_of_in(&long, 1099).is_none());
    r.on_spawn(1040, "private", Tag::None, false); // 59 hops
    assert!(r.caller_of_in(&long, 1099).is_some());
}

#[tokio::test]
async fn a_chat_run_registers_with_its_origin_and_unregisters() {
    let dir = scratch();
    let sock = dir.join("tools.sock");
    let seen = serve(&sock, "{\"ok\": true}");
    let reg = Arc::new(Registry::new());
    let hooks = ToolsHooks::new(reg.clone(), Some(sock));
    hooks
        .on_spawn(321, "forwarded:private", &chat(), None)
        .await
        .unwrap();
    assert_eq!(
        reg.caller_of_in(Path::new("/nonexistent"), 321)
            .map(|c| (c.origin, c.limited)),
        Some(("forwarded:private".into(), false))
    );
    hooks.on_exit(321).await.unwrap();
    assert!(reg.is_empty());
    assert_eq!(
        *seen.lock().unwrap(),
        vec![
            json!({"cmd": "runs.register", "pid": 321, "origin": "forwarded:private"}),
            json!({"cmd": "runs.unregister", "pid": 321})
        ]
    );
}

#[tokio::test]
async fn a_topic_run_sends_its_scope_and_the_limited_flag_goes_to_the_registry() {
    let dir = scratch();
    let sock = dir.join("tools.sock");
    let seen = serve(&sock, "{\"ok\": true}");
    let reg = Arc::new(Registry::new());
    let hooks = ToolsHooks::new(reg.clone(), Some(sock));
    let topic = Topic {
        scope: "role".into(),
        restricted: true,
        limited: true,
    };
    hooks
        .on_spawn(5, "private", &chat(), Some(&topic))
        .await
        .unwrap();
    assert!(
        reg.caller_of_in(Path::new("/nonexistent"), 5)
            .unwrap()
            .limited
    );
    assert_eq!(
        seen.lock().unwrap()[0],
        json!({"cmd": "runs.register", "pid": 5, "origin": "private", "topic": "role"})
    );
}

#[tokio::test]
async fn the_builder_is_registered_here_but_never_with_ampi_tools() {
    let dir = scratch();
    let sock = dir.join("tools.sock");
    let seen = serve(&sock, "{\"ok\": true}");
    let reg = Arc::new(Registry::new());
    let hooks = ToolsHooks::new(reg.clone(), Some(sock));
    let tag = Tag::Builder {
        profile: "main".into(),
        name: "mail".into(),
    };
    hooks.on_spawn(8, "private", &tag, None).await.unwrap();
    assert_eq!(
        reg.caller_of_in(Path::new("/nonexistent"), 8)
            .unwrap()
            .origin,
        "builder:main/mail"
    );
    assert!(seen.lock().unwrap().is_empty());
}

#[tokio::test]
async fn without_approvals_there_is_no_socket_and_only_the_registry_works() {
    let reg = Arc::new(Registry::new());
    let hooks = ToolsHooks::new(reg.clone(), None);
    hooks
        .on_spawn(
            9,
            "private",
            &chat(),
            Some(&Topic {
                scope: "s".into(),
                restricted: true,
                limited: false,
            }),
        )
        .await
        .unwrap();
    assert_eq!(reg.len(), 1);
    hooks.on_exit(9).await.unwrap();
    assert!(reg.is_empty());
}

#[tokio::test]
async fn a_refusal_or_a_dead_service_is_not_registered_only_for_a_restricted_topic() {
    let dir = scratch();
    let sock = dir.join("tools.sock");
    serve(&sock, "{\"ok\": false, \"error\": \"nope\"}");
    let hooks = ToolsHooks::new(Arc::new(Registry::new()), Some(sock));
    let restricted = Topic {
        scope: "t".into(),
        restricted: true,
        limited: false,
    };
    let open = Topic {
        scope: "t".into(),
        restricted: false,
        limited: false,
    };
    assert_eq!(
        hooks
            .on_spawn(1, "private", &chat(), Some(&restricted))
            .await,
        Err(HookError::NotRegistered)
    );
    assert_eq!(
        hooks.on_spawn(1, "private", &chat(), Some(&open)).await,
        Ok(())
    ); // logged, the run counts as unknown
    assert_eq!(hooks.on_spawn(1, "private", &chat(), None).await, Ok(()));

    let gone = ToolsHooks::new(Arc::new(Registry::new()), Some(dir.join("missing.sock")));
    assert_eq!(
        gone.on_spawn(2, "private", &chat(), Some(&restricted))
            .await,
        Err(HookError::NotRegistered)
    );
    let Err(HookError::Failed(msg)) = gone.on_spawn(2, "private", &chat(), Some(&open)).await
    else {
        panic!("a dead service with an open topic is an ordinary error");
    };
    assert!(
        msg.ends_with("is not reachable (FileNotFoundError)"),
        "{msg}"
    );
    assert!(gone.on_exit(2).await.is_err()); // the runner ignores it
}

#[tokio::test]
async fn ask_maps_errors_to_the_python_texts() {
    let dir = scratch();
    let short = Duration::from_millis(300);
    let missing = dir.join("none.sock");
    let e = ask(&missing, &json!({}), short).await.unwrap_err();
    assert_eq!(
        e,
        ServiceError::Unavailable(format!(
            "service at {} is not reachable (FileNotFoundError)",
            missing.display()
        ))
    );
    assert!(e.is_unavailable());

    // a file that is not a socket: Python's ConnectionRefusedError
    let file = dir.join("file");
    std::fs::write(&file, "x").unwrap();
    let e = ask(&file, &json!({}), short).await.unwrap_err();
    assert!(
        e.is_unavailable() && e.message().contains("is not reachable ("),
        "{e}"
    );

    let sock = dir.join("broken.sock");
    serve(&sock, "not json");
    let e = ask(&sock, &json!({}), short).await.unwrap_err();
    assert_eq!(
        e,
        ServiceError::Failed(format!("service at {} sent a broken reply", sock.display()))
    );
    let sock = dir.join("list.sock");
    serve(&sock, "[1]");
    assert!(
        matches!(ask(&sock, &json!({}), short).await, Err(ServiceError::Failed(m)) if m.ends_with("sent a broken reply"))
    );
    let sock = dir.join("empty.sock");
    serve(&sock, "");
    assert!(
        matches!(ask(&sock, &json!({}), short).await, Err(ServiceError::Failed(m)) if m.ends_with("sent a broken reply"))
    );

    // a service that takes the request and never answers
    let sock = dir.join("slow.sock");
    let listener = UnixListener::bind(&sock).unwrap();
    tokio::spawn(async move {
        let (s, _) = listener.accept().await.unwrap();
        tokio::time::sleep(Duration::from_secs(5)).await;
        drop(s);
    });
    let e = ask(&sock, &json!({}), short).await.unwrap_err();
    assert_eq!(
        e,
        ServiceError::Failed(format!(
            "service at {} failed: TimeoutError",
            sock.display()
        ))
    );
}
