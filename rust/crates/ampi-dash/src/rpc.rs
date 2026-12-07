//! A typed `ask` (P18): connect, write one request line, read the reply to end of stream into bytes
//! (capped), and deserialise those bytes straight into the page's struct. No `serde_json::Value` tree
//! of the reply is built, so the memory of a reply is the bytes plus the typed result.
//!
//! The classification of failures is unix-rpc's `AskError` (`Connect`, `Timeout`, `TooLarge`, `Empty`,
//! `BadJson`, `Io`), as in `unix_rpc::client::ask_async`. The `{"ok": ..., "error": ...}` envelope is
//! read in a first pass that skips every other field, then the same bytes are read as the typed struct.
//!
//! FOLLOW-UP: this moves into unix-rpc as `ask_typed` (with the deadline) when the shared crate's main
//! is open again; until then the pinned rev is used for the framing writer only.

use std::io;
use std::path::Path;
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde::de::DeserializeOwned;
use serde_json::Value;
use tokio::io::AsyncReadExt;
use tokio::net::UnixStream;
use tokio::time::timeout;
use unix_rpc::frame::r#async::write_request;
use unix_rpc::{AskError, Limits};

/// What the daemon said: the typed reply, or its refusal (`error`, when it sent text).
#[derive(Debug)]
pub enum Reply<T> {
    Done(T),
    Refused(Option<String>),
}

#[derive(Deserialize)]
struct Envelope {
    ok: Option<Value>,
    error: Option<Value>,
}

/// One request, one reply. Every wait is also bounded by `deadline` (the request's whole budget).
pub async fn ask<T: DeserializeOwned>(
    path: &Path,
    req: &Value,
    l: &Limits,
    deadline: Instant,
) -> Result<Reply<T>, AskError> {
    let left = || deadline.saturating_duration_since(Instant::now());
    let mut stream = match timeout(l.connect_timeout.min(left()), connect(path)).await {
        Ok(Ok(s)) => s,
        Ok(Err(e)) => return Err(AskError::Connect(e)),
        Err(_) => return Err(AskError::Connect(io::ErrorKind::TimedOut.into())),
    };
    let writing = Limits {
        write_timeout: l.write_timeout.min(left()),
        ..*l
    };
    write_request(&mut stream, req, &writing)
        .await
        .map_err(|e| {
            if matches!(
                e.kind(),
                io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
            ) {
                AskError::Timeout
            } else {
                AskError::Io(e)
            }
        })?;
    let bytes = read_all(&mut stream, l.max_reply, l.reply_timeout.min(left())).await?;
    let cmd = req.get("cmd").and_then(Value::as_str).unwrap_or("?");
    parse(&bytes, cmd)
}

/// The reply to end of stream, at most `max` bytes, within `within`.
async fn read_all(s: &mut UnixStream, max: usize, within: Duration) -> Result<Vec<u8>, AskError> {
    let mut buf = Vec::new();
    let limit = u64::try_from(max).unwrap_or(u64::MAX).saturating_add(1);
    match timeout(within, s.take(limit).read_to_end(&mut buf)).await {
        Err(_) => return Err(AskError::Timeout),
        Ok(Err(e)) => return Err(AskError::Io(e)),
        Ok(Ok(_)) => {}
    }
    if buf.len() > max {
        return Err(AskError::TooLarge);
    }
    if buf.is_empty() {
        return Err(AskError::Empty);
    }
    Ok(buf)
}

fn parse<T: DeserializeOwned>(bytes: &[u8], cmd: &str) -> Result<Reply<T>, AskError> {
    // Only an object is a reply (serde would also read a struct from an array).
    if bytes.iter().find(|b| !b.is_ascii_whitespace()) != Some(&b'{') {
        return Err(AskError::BadJson);
    }
    let envelope: Envelope = serde_json::from_slice(bytes).map_err(|_| AskError::BadJson)?;
    if envelope.ok != Some(Value::Bool(true)) {
        let text = envelope.error.and_then(|e| match e {
            Value::String(s) => Some(s),
            _ => None,
        });
        return Ok(Reply::Refused(text));
    }
    serde_json::from_slice::<T>(bytes)
        .map(Reply::Done)
        .map_err(|e| {
            // The category only: the text of serde's error quotes the daemon's data.
            log::warn!("{cmd}: the reply does not fit ({:?})", e.classify());
            AskError::BadJson
        })
}

/// Connects, retrying `WouldBlock` (a full accept queue) every 10 ms; the caller's timeout bounds it.
async fn connect(path: &Path) -> io::Result<UnixStream> {
    loop {
        match UnixStream::connect(path).await {
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            other => return other,
        }
    }
}
