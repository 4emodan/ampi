//! The hyper client on real sockets: keep-alive on one connection, a streamed download through `.part`, a request
//! timeout, and TLS (a server on a thread with the fixture leaf, `Roots::Pem` and, in a child process, the
//! `SSL_CERT_FILE` seam of the harness through `Roots::Native`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

mod support;

use std::io::{Read, Write};
use std::net::TcpListener;
use std::sync::Arc;
use std::time::Duration;

use channel_telegram::api::Http;
use channel_telegram::api::{
    Api, ApiError, HttpRequest, HyperHttp, ManualClock, NetworkKind, Roots, TokioClock,
};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use support::{FakeBot, TOKEN};

const CA: &[u8] = include_bytes!("fixtures/ca.pem");
const LEAF: &[u8] = include_bytes!("fixtures/leaf.pem");
const KEY: &[u8] = include_bytes!("fixtures/leaf.key");

fn plain(bot: &FakeBot) -> Api {
    let http = Arc::new(HyperHttp::new(&bot.url(), &Roots::Pem(CA.to_vec()), true).unwrap());
    Api::new(TOKEN, http, Arc::new(TokioClock))
}

#[tokio::test]
async fn calls_reuse_one_connection() {
    let bot = FakeBot::start().await;
    let api = plain(&bot);
    for _ in 0..4 {
        assert_eq!(api.get_me().await.unwrap()["username"], "test_bot");
    }
    assert_eq!(bot.connections(), 1, "HTTP/1.1 keep-alive");
}

#[tokio::test]
async fn a_download_is_streamed_to_part_then_renamed() {
    let bot = FakeBot::start().await;
    let api = plain(&bot);
    let bytes: Vec<u8> = (0..200_000u32).map(|i| (i % 251) as u8).collect();
    bot.put_file("files/abc", &bytes);
    let dir = std::env::temp_dir().join(format!("ampi-dl-{}", std::process::id()));
    let dest = dir.join("sub").join("f.bin");
    api.download_file("files/abc", &dest).await.unwrap();
    assert_eq!(std::fs::read(&dest).unwrap(), bytes);
    assert!(!dest.with_file_name("f.bin.part").exists());
    let e = api
        .download_file("files/none", &dest.with_file_name("g.bin"))
        .await
        .unwrap_err();
    assert_eq!(e.to_string(), "download: HTTP 404");
    assert!(!dest.with_file_name("g.bin").exists() && !dest.with_file_name("g.bin.part").exists());
    std::fs::remove_dir_all(&dir).unwrap();
}

#[tokio::test]
async fn a_server_that_never_answers_is_a_timeout() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    tokio::spawn(async move {
        let (_sock, _) = listener.accept().await.unwrap();
        tokio::time::sleep(Duration::from_secs(30)).await;
    });
    let http = HyperHttp::new(&url, &Roots::Pem(CA.to_vec()), true).unwrap();
    let req = HttpRequest {
        path: "/botX/getMe".into(),
        content_type: "application/json".into(),
        body: b"{}".to_vec(),
        timeout: Duration::from_millis(150),
    };
    let e = http.post(req).await.unwrap_err();
    assert_eq!(e.0, NetworkKind::Timeout);
}

/// A server that reads the request body `step` bytes at a time with `pause` between, or (`pause` of `None`) stops
/// reading after the first step; it answers `{"ok":true,"result":true}` once the whole body is in.
async fn slow_reader(step: usize, pause: Option<Duration>) -> String {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.unwrap();
        let mut head = Vec::new();
        let mut one = [0u8; 1];
        while !head.ends_with(b"\r\n\r\n") {
            if sock.read(&mut one).await.unwrap_or(0) == 0 {
                return;
            }
            head.push(one[0]);
        }
        let text = String::from_utf8_lossy(&head).to_ascii_lowercase();
        let len: usize = text
            .lines()
            .find_map(|l| {
                l.strip_prefix("content-length:")
                    .map(|v| v.trim().parse().unwrap())
            })
            .unwrap();
        let mut got = 0;
        let mut buf = vec![0u8; step];
        while got < len {
            let n = sock.read(&mut buf).await.unwrap_or(0);
            if n == 0 {
                return;
            }
            got += n;
            match pause {
                Some(p) => tokio::time::sleep(p).await,
                None => {
                    tokio::time::sleep(Duration::from_secs(60)).await;
                    return;
                }
            }
        }
        let body = br#"{"ok":true,"result":true}"#;
        let reply = format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n", body.len());
        let _ = sock.write_all(reply.as_bytes()).await;
        let _ = sock.write_all(body).await;
        tokio::time::sleep(Duration::from_secs(1)).await;
    });
    url
}

fn upload(len: usize, timeout: Duration) -> HttpRequest {
    HttpRequest {
        path: "/botX/sendDocument".into(),
        content_type: "multipart/form-data; boundary=b".into(),
        body: vec![7u8; len],
        timeout,
    }
}

/// httpx's `timeout=T` is per operation: an upload that takes far longer than `T` in all but never waits `T` for
/// the socket is not cut off.
#[tokio::test]
async fn a_slow_upload_that_keeps_moving_outlasts_the_timeout() {
    // about 25 MB/s; the kernel buffers some megabytes, and Linux wakes a blocked writer only when a third of its
    // send buffer is free, so the socket moves in bursts some tens of milliseconds apart
    let url = slow_reader(256 * 1024, Some(Duration::from_millis(10))).await;
    let http = HyperHttp::new(&url, &Roots::Pem(CA.to_vec()), true).unwrap();
    let timeout = Duration::from_millis(400);
    let t = std::time::Instant::now();
    let r = http.post(upload(80 * 1024 * 1024, timeout)).await.unwrap();
    assert_eq!(r.status, 200);
    assert!(
        t.elapsed() > timeout * 2,
        "the test must take longer than the timeout to mean anything: {:?}",
        t.elapsed()
    );
}

/// ... and one that stalls for `T` is.
#[tokio::test]
async fn an_upload_that_stalls_is_a_timeout() {
    let url = slow_reader(64 * 1024, None).await;
    let http = HyperHttp::new(&url, &Roots::Pem(CA.to_vec()), true).unwrap();
    let t = std::time::Instant::now();
    // larger than what the kernel buffers on both ends of the socket take
    let e = http
        .post(upload(96 * 1024 * 1024, Duration::from_millis(300)))
        .await
        .unwrap_err();
    assert_eq!(e.0, NetworkKind::Timeout);
    assert!(t.elapsed() < Duration::from_secs(5), "{:?}", t.elapsed());
}

#[allow(deprecated)] // the ring provider, as in `HyperHttp` (the replacement needs another feature)
/// A one-shot HTTPS server on a thread: answers every request on one connection with a `getMe` reply.
fn tls_server() -> u16 {
    let certs: Vec<CertificateDer<'static>> = CertificateDer::pem_slice_iter(LEAF)
        .map(Result::unwrap)
        .collect();
    let key = PrivateKeyDer::from_pem_slice(KEY).unwrap();
    let cfg = rustls::ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .unwrap()
    .with_no_client_auth()
    .with_single_cert(certs, key)
    .unwrap();
    let cfg = Arc::new(cfg);
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    std::thread::spawn(move || {
        for sock in listener.incoming() {
            let Ok(sock) = sock else { return };
            let cfg = cfg.clone();
            std::thread::spawn(move || {
                let Ok(conn) = rustls::ServerConnection::new(cfg) else {
                    return;
                };
                let mut tls = rustls::StreamOwned::new(conn, sock);
                let mut buf = Vec::new();
                let mut chunk = [0u8; 2048];
                loop {
                    while !buf.windows(4).any(|w| w == b"\r\n\r\n") {
                        match tls.read(&mut chunk) {
                            Ok(0) | Err(_) => return,
                            Ok(n) => buf.extend_from_slice(&chunk[..n]),
                        }
                    }
                    let end = buf.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
                    let head = String::from_utf8_lossy(&buf[..end]).to_ascii_lowercase();
                    let len = head
                        .lines()
                        .find_map(|l| {
                            l.strip_prefix("content-length:")
                                .map(|v| v.trim().parse::<usize>().unwrap_or(0))
                        })
                        .unwrap_or(0);
                    while buf.len() < end + len {
                        match tls.read(&mut chunk) {
                            Ok(0) | Err(_) => return,
                            Ok(n) => buf.extend_from_slice(&chunk[..n]),
                        }
                    }
                    buf.drain(..end + len);
                    let body = br#"{"ok":true,"result":{"id":777,"username":"tls_bot"}}"#;
                    let reply = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                        body.len()
                    );
                    if tls.write_all(reply.as_bytes()).is_err()
                        || tls.write_all(body).is_err()
                        || tls.flush().is_err()
                    {
                        return;
                    }
                }
            });
        }
    });
    port
}

#[tokio::test]
async fn https_with_the_fixture_ca_works_and_an_untrusted_server_is_a_tls_error() {
    let port = tls_server();
    let url = format!("https://localhost:{port}");
    let http = Arc::new(HyperHttp::new(&url, &Roots::Pem(CA.to_vec()), false).unwrap());
    let api = Api::new(TOKEN, http, Arc::new(TokioClock));
    assert_eq!(api.get_me().await.unwrap()["username"], "tls_bot");
    assert_eq!(api.get_me().await.unwrap()["username"], "tls_bot");

    // the leaf alone as the only trust anchor is no CA for itself: the handshake is refused, and nothing leaks the URL
    let http = Arc::new(HyperHttp::new(&url, &Roots::Pem(LEAF.to_vec()), false).unwrap());
    let api = Api::new(TOKEN, http, Arc::new(ManualClock::new()));
    let e = api.get_me().await.unwrap_err();
    assert!(
        matches!(
            e,
            ApiError::Network {
                kind: NetworkKind::Tls,
                ..
            }
        ),
        "{e:?}"
    );
    assert!(
        !e.to_string().contains("localhost") && !e.to_string().contains(TOKEN),
        "{e}"
    );

    // plain http is refused by an https-only client
    let http = HyperHttp::new(
        &format!("http://127.0.0.1:{port}"),
        &Roots::Pem(CA.to_vec()),
        false,
    )
    .unwrap();
    let r = http
        .post(HttpRequest {
            path: "/x".into(),
            content_type: "application/json".into(),
            body: vec![],
            timeout: Duration::from_secs(2),
        })
        .await;
    assert!(r.is_err());
}

/// The harness seam: `SSL_CERT_FILE` names the trusted CA and `Roots::Native` honours it. Needs an environment
/// variable set before the process starts, so the test runs itself as a child.
#[test]
fn ssl_cert_file_is_honoured_by_native_roots() {
    if std::env::var_os("AMPI_TLS_CHILD").is_some() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let port: u16 = std::env::var("AMPI_TLS_PORT").unwrap().parse().unwrap();
            let http = Arc::new(
                HyperHttp::new(&format!("https://localhost:{port}"), &Roots::Native, false)
                    .unwrap(),
            );
            let api = Api::new(TOKEN, http, Arc::new(TokioClock));
            assert_eq!(api.get_me().await.unwrap()["username"], "tls_bot");
        });
        return;
    }
    let port = tls_server();
    let ca_path = format!("{}/tests/fixtures/ca.pem", env!("CARGO_MANIFEST_DIR"));
    let out = std::process::Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "ssl_cert_file_is_honoured_by_native_roots",
            "--nocapture",
            "--test-threads=1",
        ])
        .env("AMPI_TLS_CHILD", "1")
        .env("AMPI_TLS_PORT", port.to_string())
        .env("SSL_CERT_FILE", &ca_path)
        .env_remove("SSL_CERT_DIR")
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "child failed:\n{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
}
