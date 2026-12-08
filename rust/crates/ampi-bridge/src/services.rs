//! The helper daemons' Unix sockets, from the bridge's side: a port of `src/assistant_bridge/services.py` (`ask`,
//! `ServiceError`, `ServiceUnavailable`). Only the package installer (`ampi-pkg`) is asked from here; the other
//! services of that module (ampi-tools, tg-reader) belong to later stages.
//!
//! **The texts are the contract.** A failure here ends up in what `claude` reads (`permissions.py:217`, `:237`,
//! `:239`), and those texts carry the name of the Python exception class (`type(e).__name__`). Rust has no such
//! classes, so [`exception_name`] maps the OS error number the way CPython's `OSError` constructor does (design
//! S10, "error text built from Python exception class names"):
//!
//! | Python | here |
//! |---|---|
//! | `FileNotFoundError` | `ENOENT` |
//! | `ConnectionRefusedError` | `ECONNREFUSED` |
//! | `PermissionError` | `EACCES`, `EPERM` |
//! | `TimeoutError` | the 10 s connect limit, a reply that does not arrive, `ETIMEDOUT` |
//! | `OSError` | everything else without its own subclass (`ENAMETOOLONG`, `EINVAL`, ...) |
//! | the other `OSError` subclasses | by errno, see the function |
//!
//! The one case that is no exception at all is `sent a broken reply` (a reply that is empty, not JSON, or not an
//! object).
//!
//! Differences from Python that no test can reach, listed in the report: the reply is parsed by `serde_json` (it
//! refuses `NaN`, lone surrogates and integers beyond 64 bits, which `json.loads` accepts; the helper never sends
//! them), and a reply of more than 64 MiB is "a broken reply" where Python would read it all.

use std::fmt;
use std::io;
use std::path::Path;
use std::time::Duration;

use pyjson::{Dict, PyStr, Value};
use unix_rpc::{AskError, Limits, client};

/// Python's `ServiceError` (the request may have been delivered) and its subclass `ServiceUnavailable` (it was
/// certainly not). `Display` is the exception's `str`, which is what the callers put into their texts.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ServiceError {
    /// `ServiceUnavailable`: the connection itself failed.
    Unavailable(String),
    /// `ServiceError`: the connection worked and something went wrong after it.
    Failed(String),
}

impl ServiceError {
    /// `isinstance(e, ServiceUnavailable)`.
    #[must_use]
    pub fn is_unavailable(&self) -> bool {
        matches!(self, Self::Unavailable(_))
    }
}

impl fmt::Display for ServiceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unavailable(s) | Self::Failed(s) => f.write_str(s),
        }
    }
}

impl std::error::Error for ServiceError {}

/// Time allowed to connect (`asyncio.wait_for(open_unix_connection(...), 10)`).
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// `asyncio.open_unix_connection(path, limit=64 MiB)`'s buffer, the nearest thing Python has to a reply limit.
const MAX_REPLY: usize = 64 * 1024 * 1024;

/// `type(e).__name__` of the exception Python raises for this error: the `OSError` subclass for its errno.
#[must_use]
pub fn exception_name(e: &io::Error) -> &'static str {
    use io::ErrorKind as K;
    match e.raw_os_error() {
        // EPERM, EACCES
        Some(1 | 13) => "PermissionError",
        Some(2) => "FileNotFoundError",
        Some(3) => "ProcessLookupError",
        Some(4) => "InterruptedError",
        Some(10) => "ChildProcessError",
        // EAGAIN, EALREADY, EINPROGRESS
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
        Some(_) => "OSError",
        // An error that did not come from a system call (our own timeouts, a closed stream).
        None => match e.kind() {
            K::TimedOut => "TimeoutError",
            K::BrokenPipe => "BrokenPipeError",
            K::ConnectionReset => "ConnectionResetError",
            K::ConnectionRefused => "ConnectionRefusedError",
            K::NotFound => "FileNotFoundError",
            K::PermissionDenied => "PermissionError",
            _ => "OSError",
        },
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
pub async fn ask(
    path: &str,
    payload: &serde_json::Value,
    timeout: Duration,
) -> Result<Dict, ServiceError> {
    let limits = Limits {
        max_request: MAX_REPLY,
        max_reply: MAX_REPLY,
        connect_timeout: CONNECT_TIMEOUT,
        request_timeout: timeout,
        reply_timeout: timeout,
        // Python's `drain()` has no limit of its own: the reply timeout is the nearest equivalent.
        write_timeout: timeout,
    };
    let broken = || ServiceError::Failed(format!("service at {path} sent a broken reply"));
    let reply = match client::ask_async(Path::new(path), payload, &limits).await {
        Ok(v) => v,
        Err(AskError::Connect(e)) => {
            return Err(ServiceError::Unavailable(format!(
                "service at {path} is not reachable ({})",
                exception_name(&e)
            )));
        }
        Err(AskError::Timeout) => {
            return Err(ServiceError::Failed(format!(
                "service at {path} failed: TimeoutError"
            )));
        }
        Err(AskError::Io(e)) => {
            return Err(ServiceError::Failed(format!(
                "service at {path} failed: {}",
                exception_name(&e)
            )));
        }
        Err(AskError::Empty | AskError::BadJson | AskError::TooLarge) => return Err(broken()),
    };
    match &reply {
        serde_json::Value::Object(o) => Ok(py_dict(o)),
        _ => Err(broken()),
    }
}

/// A `serde_json` value as the Python object `json.loads` would have made (an integer that fits 64 bits is an
/// `int`, a number with a fraction or exponent a `float`, objects keep their order).
#[must_use]
pub fn py_value(v: &serde_json::Value) -> Value {
    use serde_json::Value as J;
    match v {
        J::Null => Value::Null,
        J::Bool(b) => Value::Bool(*b),
        J::Number(n) => {
            if let Some(i) = n.as_i64() {
                Value::int(i)
            } else if let Some(i) = n
                .as_u64()
                .and_then(|u| pyjson::PyInt::from_decimal(&u.to_string()))
            {
                Value::Int(i)
            } else {
                Value::Float(n.as_f64().unwrap_or(f64::NAN))
            }
        }
        J::String(s) => Value::Str(PyStr::from(s.as_str())),
        J::Array(a) => Value::List(a.iter().map(py_value).collect()),
        J::Object(o) => Value::Dict(py_dict(o)),
    }
}

/// A JSON object as the `dict` `json.loads` would have made.
#[must_use]
pub fn py_dict(o: &serde_json::Map<String, serde_json::Value>) -> Dict {
    let mut d = Dict::new();
    for (k, x) in o {
        d.insert(PyStr::from(k.as_str()), py_value(x));
    }
    d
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
        assert_eq!(name(32), "BrokenPipeError");
        assert_eq!(name(104), "ConnectionResetError");
        assert_eq!(name(36), "OSError"); // ENAMETOOLONG has no class of its own
        assert_eq!(name(22), "OSError");
        assert_eq!(
            exception_name(&io::ErrorKind::TimedOut.into()),
            "TimeoutError"
        );
        assert_eq!(exception_name(&io::ErrorKind::Other.into()), "OSError");
    }

    #[test]
    fn numbers_keep_their_python_type() {
        let v =
            py_value(&serde_json::json!({"a": 1, "b": 1.0, "c": 18_446_744_073_709_551_615u64}));
        let Value::Dict(ref d) = v else {
            panic!("a dict")
        };
        assert!(matches!(d.get(&PyStr::from("a")), Some(Value::Int(_))));
        assert!(matches!(d.get(&PyStr::from("b")), Some(Value::Float(f)) if *f == 1.0));
        assert!(
            matches!(d.get(&PyStr::from("c")), Some(Value::Int(n)) if n.digits() == "18446744073709551615")
        );
    }
}
