//! The package-installer client (`services.py`): the texts that reach claude, with Python's exception class names.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use ampi_bridge::services::ServiceError;
use pyjson::PyStr;
use serde_json::json;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;

fn dir() -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-svc-rs-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(&p).unwrap();
    p.canonicalize().unwrap()
}

const T: Duration = Duration::from_secs(5);

/// `services::ask` with the request given as `serde_json` (the cases below are written that way).
async fn ask(
    path: impl AsRef<std::path::Path>,
    payload: &serde_json::Value,
    timeout: Duration,
) -> Result<pyjson::Dict, ServiceError> {
    let payload = pyjson::loads(&payload.to_string()).unwrap();
    ampi_bridge::services::ask(path.as_ref(), &payload, timeout).await
}

fn text(e: ServiceError) -> (bool, String) {
    (e.is_unavailable(), e.to_string())
}

#[tokio::test]
async fn a_missing_socket() {
    let p = dir().join("x.sock");
    let path = p.to_string_lossy().into_owned();
    let e = ask(&path, &json!({"cmd": "plan"}), T).await.unwrap_err();
    assert_eq!(
        text(e),
        (
            true,
            format!("service at {path} is not reachable (FileNotFoundError)")
        )
    );
}

#[tokio::test]
async fn a_path_through_a_file_and_a_path_that_is_too_long() {
    let d = dir();
    std::fs::write(d.join("file"), "x").unwrap();
    let path = d.join("file").join("x.sock").to_string_lossy().into_owned();
    let e = ask(&path, &json!({}), T).await.unwrap_err();
    assert_eq!(
        text(e),
        (
            true,
            format!("service at {path} is not reachable (NotADirectoryError)")
        )
    );
    let long = format!("/tmp/{}", "a".repeat(200));
    let e = ask(&long, &json!({}), T).await.unwrap_err();
    assert_eq!(
        text(e),
        (
            true,
            format!("service at {long} is not reachable (OSError)")
        )
    );
}

#[tokio::test]
async fn a_socket_nobody_listens_at() {
    let p = dir().join("x.sock");
    drop(std::os::unix::net::UnixListener::bind(&p).unwrap());
    let path = p.to_string_lossy().into_owned();
    let e = ask(&path, &json!({}), T).await.unwrap_err();
    assert_eq!(
        text(e),
        (
            true,
            format!("service at {path} is not reachable (ConnectionRefusedError)")
        )
    );
}

#[tokio::test]
async fn a_socket_that_may_not_be_opened() {
    if rustix::process::getuid().is_root() {
        return;
    }
    let p = dir().join("x.sock");
    let _l = std::os::unix::net::UnixListener::bind(&p).unwrap();
    std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o000)).unwrap();
    let path = p.to_string_lossy().into_owned();
    let e = ask(&path, &json!({}), T).await.unwrap_err();
    assert_eq!(
        text(e),
        (
            true,
            format!("service at {path} is not reachable (PermissionError)")
        )
    );
}

async fn serve_once(p: &std::path::Path, reply: &'static [u8]) {
    let l = UnixListener::bind(p).unwrap();
    tokio::spawn(async move {
        let (s, _) = l.accept().await.unwrap();
        let mut r = BufReader::new(s);
        let mut line = String::new();
        r.read_line(&mut line).await.unwrap();
        r.get_mut().write_all(reply).await.unwrap();
    });
}

#[tokio::test]
async fn replies_that_are_no_dict_are_broken() {
    for (n, reply) in [&b""[..], b"{nope\n", b"[1]\n", b"3\n", b"null\n", b"NaN\n"]
        .into_iter()
        .enumerate()
    {
        let p = dir().join(format!("{n}.sock"));
        serve_once(&p, reply).await;
        let path = p.to_string_lossy().into_owned();
        let e = ask(&path, &json!({"cmd": "plan"}), T).await.unwrap_err();
        assert_eq!(
            text(e),
            (false, format!("service at {path} sent a broken reply")),
            "{reply:?}"
        );
    }
}

#[tokio::test]
async fn a_reply_that_does_not_come_is_a_timeout() {
    let p = dir().join("x.sock");
    let l = UnixListener::bind(&p).unwrap();
    tokio::spawn(async move {
        let (s, _) = l.accept().await.unwrap();
        tokio::time::sleep(Duration::from_secs(30)).await;
        drop(s);
    });
    let path = p.to_string_lossy().into_owned();
    let started = std::time::Instant::now();
    let e = ask(&path, &json!({}), Duration::from_millis(300))
        .await
        .unwrap_err();
    assert_eq!(
        text(e),
        (false, format!("service at {path} failed: TimeoutError"))
    );
    assert!(started.elapsed() < Duration::from_secs(5));
}

#[tokio::test]
async fn a_good_reply_is_a_dict_in_order() {
    let p = dir().join("x.sock");
    serve_once(&p, b"{\"ok\": true, \"new\": [\"a\", \"b\"], \"n\": 1.0}\n").await;
    let d = ask(&p, &json!({"cmd": "plan"}), T).await.unwrap();
    let keys: Vec<String> = d.keys().map(|k| k.to_string_lossy().into_owned()).collect();
    assert_eq!(keys, ["ok", "new", "n"]);
    assert!(d.contains_key(&PyStr::from("ok")));
}
