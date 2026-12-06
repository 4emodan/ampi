#![cfg(target_os = "linux")]
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::type_complexity)]
//! The accept loop on a real Unix socket: one request per connection, twelve places, headers on the wire.

mod common;

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use ampi_dash::app::App;
use ampi_dash::server::{CONNECTIONS, serve_with};
use common::*;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener, UnixStream};

fn start(fake: &Fake, places: usize) -> (PathBuf, tokio::task::JoinHandle<()>) {
    let path = std::env::temp_dir().join(format!(
        "ampi-dash-front-{}-{}.sock",
        std::process::id(),
        places
    ));
    let _ = std::fs::remove_file(&path);
    let listener = UnixListener::bind(&path).unwrap();
    let app = Arc::new(App::new(URL, fake.path.clone()).unwrap());
    (
        path,
        tokio::spawn(async move {
            let _ = serve_with(listener, app, places).await;
        }),
    )
}

fn request(path: &str) -> String {
    format!("GET {path} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n")
}

async fn read_all(s: &mut UnixStream) -> String {
    let mut buf = Vec::new();
    let _ = tokio::time::timeout(Duration::from_secs(5), s.read_to_end(&mut buf)).await;
    String::from_utf8_lossy(&buf).into_owned()
}

#[test]
fn twelve_connections_as_dash_py() {
    assert_eq!(CONNECTIONS, 12);
}

#[tokio::test]
async fn it_speaks_http_on_the_socket_with_the_headers() {
    let fake = Fake::start(daemon("t", "watcher:p/w1"));
    let (path, task) = start(&fake, 12);
    for target in ["/", "/nope", "/ampi.css", "/login?k=short"] {
        let mut s = UnixStream::connect(&path).await.unwrap();
        s.write_all(request(target).as_bytes()).await.unwrap();
        let text = read_all(&mut s).await.to_lowercase();
        assert!(text.starts_with("http/1.1 "), "{text}");
        for h in [
            "content-security-policy: default-src 'none'",
            "cache-control: no-store",
            "x-frame-options: deny",
        ] {
            assert!(text.contains(h), "{target}: {h}\n{text}");
        }
    }
    // a request that is not HTTP at all gets nothing dangerous and does not hold the loop
    let mut s = UnixStream::connect(&path).await.unwrap();
    s.write_all(b"\x00\x01garbage\r\n\r\n").await.unwrap();
    let _ = read_all(&mut s).await;
    let mut s = UnixStream::connect(&path).await.unwrap();
    s.write_all(request("/nope").as_bytes()).await.unwrap();
    assert!(read_all(&mut s).await.starts_with("HTTP/1.1 404"));
    task.abort();
}

#[tokio::test]
async fn a_full_house_waits_for_a_place() {
    let fake = Fake::start(daemon("t", "watcher:p/w1"));
    let (path, task) = start(&fake, 1);
    // A takes the only place and says nothing.
    let a = UnixStream::connect(&path).await.unwrap();
    tokio::time::sleep(Duration::from_millis(50)).await;
    let mut b = UnixStream::connect(&path).await.unwrap();
    b.write_all(request("/nope").as_bytes()).await.unwrap();
    let mut first = [0u8; 16];
    let waited = tokio::time::timeout(Duration::from_millis(300), b.read(&mut first)).await;
    assert!(waited.is_err(), "B must wait while A holds the place");
    drop(a);
    assert!(
        read_all(&mut b).await.starts_with("HTTP/1.1 404")
            || String::from_utf8_lossy(&first).starts_with("HTTP/1.1 404")
    );
    task.abort();
}
