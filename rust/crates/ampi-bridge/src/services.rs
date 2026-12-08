//! The helper daemons' Unix sockets, from the bridge's side: a port of `src/assistant_bridge/services.py` (`ask`,
//! `ServiceError`, `ServiceUnavailable`). **One client**: the package installer (`ampi-pkg`, asked by the permission
//! broker) and ampi-tools (the run hooks of [`crate::service_client`]) both go through [`ask`].
//!
//! **The texts are the contract.** A failure here ends up in what `claude` reads (`permissions.py:217`, `:237`,
//! `:239`), and those texts carry the name of the Python exception class (`type(e).__name__`). Rust has no such
//! classes, so [`exception_name`] maps the OS error number the way CPython's `OSError` constructor does
//! (`OSError.__new__`: errno to subclass; design S10, "error text built from Python exception class names"):
//!
//! | Python | errno |
//! |---|---|
//! | `FileNotFoundError` | `ENOENT` |
//! | `ConnectionRefusedError` | `ECONNREFUSED` |
//! | `PermissionError` | `EACCES`, `EPERM` |
//! | `TimeoutError` | the 10 s connect limit, a reply that does not arrive, `ETIMEDOUT` |
//! | `BrokenPipeError` | `EPIPE`, `ESHUTDOWN` |
//! | `ConnectionResetError`, `ConnectionAbortedError` | `ECONNRESET`, `ECONNABORTED` |
//! | `BlockingIOError` | `EAGAIN`, `EALREADY`, `EINPROGRESS` |
//! | `FileExistsError`, `NotADirectoryError`, `IsADirectoryError`, `InterruptedError`, `ChildProcessError`, `ProcessLookupError` | `EEXIST`, `ENOTDIR`, `EISDIR`, `EINTR`, `ECHILD`, `ESRCH` |
//! | `OSError` | everything else (`ENAMETOOLONG`, `EINVAL`, ...), and an error that has no errno (a path that is too long for a socket address) |
//!
//! The write of the request is one more case. When the server has closed the connection already, `write` fails with
//! `EPIPE`; asyncio turns that into a closed transport and `drain()` raises `ConnectionResetError("Connection lost")`
//! (measured 20 of 20 against a server that accepts and closes at once), so [`ask`] says `ConnectionResetError` for an
//! `EPIPE` on the write, and only there.
//!
//! The one case that is no exception at all is `sent a broken reply` (a reply that is empty, not JSON, or not an
//! object).
//!
//! # Wire format
//!
//! The request is `json.dumps(payload).encode() + b"\n"`: `pyjson::dumps` with the default options (`", "` and
//! `": "`, `ensure_ascii`, insertion order), so the bytes are Python's. The reply is read to the end of the stream
//! and parsed as `json.loads(bytes)` does: `permission_mcp::utf8::decode_json_bytes` (UTF-8 with or without a BOM,
//! encoded surrogates) and then `pyjson::loads` (`NaN`, big integers, nesting up to 9,997).
//!
//! # Differences from Python that no real service reaches
//!
//! * **Reply size.** Python's `reader.read()` has no limit (the `limit=64 MiB` of `open_unix_connection` only bounds
//!   `readline`). Here a reply of more than [`MAX_REPLY`] (64 MiB) is "a broken reply": the bridge must not be made
//!   to allocate without bound by a peer, and the services send a few hundred bytes. Both callers share this limit.
//! * A reply in UTF-16 or UTF-32 (`json.loads` would decode it) is "a broken reply"; nesting beyond 9,997 levels,
//!   where Python's `RecursionError` is not a `ValueError` and so escapes `ask`, is "a broken reply" too.
//! * Python does not time the write of the request; it is bounded by `timeout` here, so a server that never reads a
//!   large request does not hang the caller for ever.

use std::fmt;
use std::io;
use std::path::Path;
use std::time::Duration;

use permission_mcp::pytypes::{to_mapped, unmap};
use permission_mcp::utf8::decode_json_bytes;
use pyjson::{Dict, DumpOptions, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;

/// Python's `ServiceError` (the request may have been delivered) and its subclass `ServiceUnavailable` (it was
/// certainly not). `Display` is the exception's `str`, which is what the callers put into their texts.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ServiceError {
    /// `ServiceUnavailable`: `service at {path} is not reachable ({class})`, the connection itself failed.
    Unavailable(String),
    /// `ServiceError`: `service at {path} failed: {class}` or `service at {path} sent a broken reply`; the
    /// connection worked and something went wrong after it.
    Failed(String),
}

impl ServiceError {
    /// `isinstance(e, ServiceUnavailable)`.
    #[must_use]
    pub fn is_unavailable(&self) -> bool {
        matches!(self, Self::Unavailable(_))
    }

    /// The message (`str(e)`).
    #[must_use]
    pub fn message(&self) -> &str {
        match self {
            Self::Unavailable(s) | Self::Failed(s) => s,
        }
    }
}

impl fmt::Display for ServiceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.message())
    }
}

impl std::error::Error for ServiceError {}

/// Time allowed to connect (`asyncio.wait_for(open_unix_connection(...), 10)`).
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// The most a reply may be: 64 MiB, the buffer limit Python opens the connection with (see the module text for why
/// Python itself has none).
pub const MAX_REPLY: usize = 64 * 1024 * 1024;

/// `type(e).__name__` of the exception Python raises for this error: the `OSError` subclass for its errno.
#[must_use]
pub fn exception_name(e: &io::Error) -> &'static str {
    match e.raw_os_error() {
        // EPERM, EACCES
        Some(1 | 13) => "PermissionError",
        Some(2) => "FileNotFoundError",
        Some(3) => "ProcessLookupError",
        Some(4) => "InterruptedError",
        Some(10) => "ChildProcessError",
        // EAGAIN (= EWOULDBLOCK), EALREADY, EINPROGRESS
        Some(11 | 114 | 115) => "BlockingIOError",
        Some(17) => "FileExistsError",
        Some(20) => "NotADirectoryError",
        Some(21) => "IsADirectoryError",
        // EPIPE, ESHUTDOWN
        Some(32 | 108) => "BrokenPipeError",
        Some(103) => "ConnectionAbortedError",
        Some(104) => "ConnectionResetError",
        Some(110) => "TimeoutError",
        Some(111) => "ConnectionRefusedError",
        _ => "OSError",
    }
}

/// `services.ask`: sends one JSON request and returns the reply, a dict.
///
/// `timeout` is how long the reply may take (Python's keyword `timeout`; its default there is 300 s).
///
/// # Errors
/// [`ServiceError::Unavailable`] (`service at {path} is not reachable ({ExcName})`) when the connection fails;
/// [`ServiceError::Failed`] (`service at {path} failed: {ExcName}`, or `service at {path} sent a broken reply`)
/// after that.
pub async fn ask(path: &Path, payload: &Value, timeout: Duration) -> Result<Dict, ServiceError> {
    let shown = path.to_string_lossy();
    let failed = |class: &str| ServiceError::Failed(format!("service at {shown} failed: {class}"));
    let broken = || ServiceError::Failed(format!("service at {shown} sent a broken reply"));

    let mut stream = match tokio::time::timeout(CONNECT_TIMEOUT, UnixStream::connect(path)).await {
        Ok(Ok(stream)) => stream,
        Ok(Err(e)) => {
            return Err(ServiceError::Unavailable(format!(
                "service at {shown} is not reachable ({})",
                exception_name(&e)
            )));
        }
        Err(_) => {
            return Err(ServiceError::Unavailable(format!(
                "service at {shown} is not reachable (TimeoutError)"
            )));
        }
    };

    // `json.dumps(payload).encode() + b"\n"`. (An integer of more than 4,300 digits is Python's `ValueError`, which
    // `ask` does not catch; nothing builds such a request.)
    let mut line = match pyjson::dumps(payload, &DumpOptions::default()) {
        Ok(text) => text,
        Err(_) => return Err(failed("ValueError")),
    };
    line.push('\n');
    match tokio::time::timeout(timeout, stream.write_all(line.as_bytes())).await {
        Ok(Ok(())) => {}
        // asyncio: the failed `send` closes the transport and `drain()` says "Connection lost"
        Ok(Err(e)) if e.raw_os_error() == Some(32) => return Err(failed("ConnectionResetError")),
        Ok(Err(e)) => return Err(failed(exception_name(&e))),
        Err(_) => return Err(failed("TimeoutError")),
    }

    let data = match tokio::time::timeout(timeout, read_reply(&mut stream)).await {
        Ok(Ok(Some(data))) => data,
        Ok(Ok(None)) => return Err(broken()),
        Ok(Err(e)) => return Err(failed(exception_name(&e))),
        Err(_) => return Err(failed("TimeoutError")),
    };
    drop(stream);

    // (`Value` has a `Drop`, so the dict is taken out of it, not moved)
    match parse_reply(&data) {
        Some(mut value) => match &mut value {
            Value::Dict(reply) => Ok(std::mem::take(reply)),
            _ => Err(broken()),
        },
        None => Err(broken()),
    }
}

/// `reader.read()`: everything up to the end of the stream. `None`: more than [`MAX_REPLY`].
async fn read_reply(stream: &mut UnixStream) -> io::Result<Option<Vec<u8>>> {
    let mut data = Vec::new();
    let mut chunk = vec![0u8; 64 * 1024];
    loop {
        let n = stream.read(&mut chunk).await?;
        if n == 0 {
            return Ok(Some(data));
        }
        if data.len() + n > MAX_REPLY {
            return Ok(None);
        }
        data.extend_from_slice(&chunk[..n]);
    }
}

/// `json.loads(data)`; `None` is a `ValueError` (or what is taken for one, see the module text).
fn parse_reply(data: &[u8]) -> Option<Value> {
    let text = decode_json_bytes(data).ok()?;
    let (mapped, had_surrogate) = to_mapped(&text);
    let mut value = pyjson::loads(&mapped).ok()?;
    if had_surrogate {
        unmap(&mut value);
    }
    Some(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_class_names_python_gives() {
        let name = |n| exception_name(&io::Error::from_raw_os_error(n));
        assert_eq!(name(2), "FileNotFoundError");
        assert_eq!(name(111), "ConnectionRefusedError");
        assert_eq!(name(13), "PermissionError");
        assert_eq!(name(1), "PermissionError");
        assert_eq!(name(110), "TimeoutError");
        assert_eq!(name(20), "NotADirectoryError");
        assert_eq!(name(21), "IsADirectoryError");
        assert_eq!(name(17), "FileExistsError");
        assert_eq!(name(32), "BrokenPipeError");
        assert_eq!(name(108), "BrokenPipeError");
        assert_eq!(name(104), "ConnectionResetError");
        assert_eq!(name(103), "ConnectionAbortedError");
        assert_eq!(name(11), "BlockingIOError");
        assert_eq!(name(115), "BlockingIOError");
        assert_eq!(name(4), "InterruptedError");
        assert_eq!(name(3), "ProcessLookupError");
        assert_eq!(name(10), "ChildProcessError");
        assert_eq!(name(36), "OSError"); // ENAMETOOLONG has no class of its own
        assert_eq!(name(22), "OSError");
        // no errno: a name too long for a socket address, and so on
        assert_eq!(
            exception_name(&io::ErrorKind::InvalidInput.into()),
            "OSError"
        );
        assert_eq!(exception_name(&io::ErrorKind::Other.into()), "OSError");
    }

    #[test]
    fn replies_are_parsed_as_json_loads_does() {
        let dict = |bytes: &[u8]| parse_reply(bytes).filter(|v| matches!(v, Value::Dict(_)));
        // a UTF-8 BOM, NaN, an integer beyond 64 bits and nesting beyond serde_json's 128
        assert!(dict(b"\xef\xbb\xbf{\"ok\": true}").is_some());
        assert!(dict(b"{\"ok\": NaN}").is_some());
        assert!(dict(b"{\"n\": 123456789012345678901234567890}").is_some());
        let deep = format!("{{\"a\": {}{}}}", "[".repeat(200), "]".repeat(200));
        assert!(dict(deep.as_bytes()).is_some());
        // a lone surrogate escape and an encoded one
        assert!(dict(b"{\"a\": \"\\ud800\"}").is_some());
        assert!(dict(b"{\"a\": \"\xed\xa0\x80\"}").is_some());
        // not replies
        assert!(dict(b"").is_none());
        assert!(dict(b"[]").is_none());
        assert!(dict(b"{\"a\": ").is_none());
        assert!(dict(b"\xff").is_none());
        assert!(dict(b"\xef\xbb\xbf\xef\xbb\xbf{}").is_none());
    }
}
