//! Talking to the helper daemons over their Unix sockets (Python `services.py`), and the run hooks that `main.py`
//! (`:196-240`) wires between the runner, the run registry and ampi-tools.
//!
//! [`ask`] is `services.ask`: one JSON request line, the reply read to the end of the stream, the write side never
//! half-closed. The errors are Python's: [`ServiceError::Unavailable`] (`ServiceUnavailable`: the request certainly
//! was not delivered, the connection itself failed) and [`ServiceError::Failed`] (`ServiceError`), with the same
//! texts, including the Python exception class name (`type(e).__name__`) that ends up in text claude may read.

use std::io;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{Map, Value, json};
use unix_rpc::{AskError, Limits};

use crate::registry::{Registry, Tag};
use crate::runner::{BoxFuture, HookError, RunHooks, Topic};

/// (`NotRegistered` is [`HookError::NotRegistered`].)
/// Python's `ServiceError` and its subclass `ServiceUnavailable`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ServiceError {
    /// `ServiceUnavailable`: `service at {path} is not reachable ({class})`.
    Unavailable(String),
    /// `ServiceError`: `service at {path} failed: {class}` or `service at {path} sent a broken reply`.
    Failed(String),
}

impl ServiceError {
    /// The message (`str(e)`).
    #[must_use]
    pub fn message(&self) -> &str {
        match self {
            Self::Unavailable(m) | Self::Failed(m) => m,
        }
    }

    /// `isinstance(e, ServiceUnavailable)`.
    #[must_use]
    pub fn is_unavailable(&self) -> bool {
        matches!(self, Self::Unavailable(_))
    }
}

impl std::fmt::Display for ServiceError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.message())
    }
}

impl std::error::Error for ServiceError {}

/// The Python class name of an `OSError` of this kind (`type(e).__name__`): the subclasses `OSError(errno, ...)`
/// becomes, and `OSError` for the rest.
#[must_use]
pub fn oserror_class(kind: io::ErrorKind) -> &'static str {
    use io::ErrorKind as K;
    match kind {
        K::NotFound => "FileNotFoundError",
        K::PermissionDenied => "PermissionError",
        K::ConnectionRefused => "ConnectionRefusedError",
        K::ConnectionReset => "ConnectionResetError",
        K::ConnectionAborted => "ConnectionAbortedError",
        K::BrokenPipe => "BrokenPipeError",
        K::AlreadyExists => "FileExistsError",
        K::WouldBlock => "BlockingIOError",
        K::TimedOut => "TimeoutError",
        K::Interrupted => "InterruptedError",
        K::NotADirectory => "NotADirectoryError",
        K::IsADirectory => "IsADirectoryError",
        _ => "OSError",
    }
}

/// `services.ask`: sends one JSON request and returns the reply (a JSON object). `timeout` bounds the wait for the
/// reply; connecting is allowed 10 s, as in Python.
///
/// # Errors
/// [`ServiceError::Unavailable`] if the connection failed, [`ServiceError::Failed`] for anything after it.
pub async fn ask(
    path: &Path,
    payload: &Value,
    timeout: Duration,
) -> Result<Map<String, Value>, ServiceError> {
    let shown = path.display();
    let limits = Limits {
        max_request: 64 * 1024 * 1024,
        max_reply: 1 << 30,
        connect_timeout: Duration::from_secs(10),
        request_timeout: timeout,
        reply_timeout: timeout,
        write_timeout: timeout,
    };
    match unix_rpc::client::ask_async(path, payload, &limits).await {
        Ok(Value::Object(map)) => Ok(map),
        Ok(_) | Err(AskError::TooLarge | AskError::Empty | AskError::BadJson) => Err(
            ServiceError::Failed(format!("service at {shown} sent a broken reply")),
        ),
        Err(AskError::Connect(e)) => Err(ServiceError::Unavailable(format!(
            "service at {shown} is not reachable ({})",
            oserror_class(e.kind())
        ))),
        Err(AskError::Timeout) => Err(ServiceError::Failed(format!(
            "service at {shown} failed: TimeoutError"
        ))),
        Err(AskError::Io(e)) => Err(ServiceError::Failed(format!(
            "service at {shown} failed: {}",
            oserror_class(e.kind())
        ))),
    }
}

/// Python's truthiness of `reply.get("ok")`.
fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// `str(reply.get("error"))`, as far as the text goes: a string as it is, `None` for none; anything else as JSON.
fn shown(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => "None".to_owned(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Bool(true)) => "True".to_owned(),
        Some(Value::Bool(false)) => "False".to_owned(),
        Some(other) => other.to_string(),
    }
}

/// The `on_spawn` and `on_exit` of `main.py`: the run registry first, then ampi-tools (`runs.register`,
/// `runs.unregister`) when it is configured.
#[derive(Debug, Clone)]
pub struct ToolsHooks {
    registry: Arc<Registry>,
    socket: Option<PathBuf>,
    timeout: Duration,
}

impl ToolsHooks {
    /// `socket` is `config.tools.socket` when approvals are on, else `None` (no registration).
    #[must_use]
    pub fn new(registry: Arc<Registry>, socket: Option<PathBuf>) -> Self {
        Self {
            registry,
            socket,
            timeout: Duration::from_secs(10),
        }
    }

    async fn spawned(
        &self,
        pid: u32,
        origin: &str,
        tag: &Tag,
        topic: Option<&Topic>,
    ) -> Result<(), HookError> {
        self.registry.on_spawn(
            i64::from(pid),
            origin,
            tag.clone(),
            topic.is_some_and(|t| t.limited),
        );
        // The builder never talks to ampi-tools; leaving it unregistered makes it "unknown" there.
        let Some(socket) = &self.socket else {
            return Ok(());
        };
        if matches!(tag, Tag::Builder { .. }) {
            return Ok(());
        }
        let mut request = json!({"cmd": "runs.register", "pid": pid, "origin": origin});
        if let (Some(t), Some(map)) = (topic, request.as_object_mut()) {
            map.insert("topic".to_owned(), json!(t.scope));
        }
        let restricted = topic.is_some_and(|t| t.restricted);
        match ask(socket, &request, self.timeout).await {
            Err(e) => Err(if restricted {
                HookError::NotRegistered
            } else {
                HookError::Failed(e.to_string())
            }),
            Ok(reply) if !truthy(reply.get("ok")) => {
                if restricted {
                    return Err(HookError::NotRegistered);
                }
                // the run then counts as "unknown" (everything asks the owner)
                log::warn!(
                    target: "assistant_bridge",
                    "ampi-tools refused to register run {pid}: {}",
                    shown(reply.get("error"))
                );
                Ok(())
            }
            Ok(_) => Ok(()),
        }
    }
}

impl RunHooks for ToolsHooks {
    fn on_spawn<'a>(
        &'a self,
        pid: u32,
        origin: &'a str,
        tag: &'a Tag,
        topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>> {
        Box::pin(self.spawned(pid, origin, tag, topic))
    }

    fn on_exit(&self, pid: u32) -> BoxFuture<'_, Result<(), HookError>> {
        Box::pin(async move {
            self.registry.on_exit(i64::from(pid));
            if let Some(socket) = &self.socket {
                ask(
                    socket,
                    &json!({"cmd": "runs.unregister", "pid": pid}),
                    self.timeout,
                )
                .await
                .map_err(|e| HookError::Failed(e.to_string()))?;
            }
            Ok(())
        })
    }
}
