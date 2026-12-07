//! A scripted [`Http`] for tests: replies are queued, every request is recorded, nothing touches the network.
//! With a [`ManualClock`](super::ManualClock) the whole retry schedule runs in virtual time.

use std::collections::VecDeque;
use std::path::Path;
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use channel::Fut;
use serde_json::Value;

use super::error::NetworkKind;
use super::http::{DownloadError, Http, HttpRequest, HttpResponse, TransportError};

/// What the next `post` does.
#[derive(Clone, Debug)]
pub enum Step {
    /// Answers with this status and body.
    Reply(u16, Vec<u8>),
    /// Fails like the transport.
    Fail(NetworkKind),
}

/// What the next `download` does.
#[derive(Clone, Debug)]
pub enum DownloadStep {
    /// Answers this status; a 200 writes the bytes to the file.
    Reply(u16, Vec<u8>),
    /// Writes these bytes and then breaks the connection.
    BreakAfter(Vec<u8>),
    /// Fails like the transport before any byte.
    Fail(NetworkKind),
}

#[derive(Default)]
struct State {
    steps: VecDeque<Step>,
    downloads: VecDeque<DownloadStep>,
    requests: Vec<HttpRequest>,
    download_paths: Vec<String>,
}

/// The script.
#[derive(Default)]
pub struct ScriptedHttp {
    state: Mutex<State>,
}

impl ScriptedHttp {
    /// An empty script.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    fn st(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Queues a JSON reply.
    pub fn reply(&self, status: u16, body: &Value) {
        self.st()
            .steps
            .push_back(Step::Reply(status, body.to_string().into_bytes()));
    }

    /// Queues `{"ok": true, "result": result}`.
    pub fn ok(&self, result: Value) {
        self.reply(200, &serde_json::json!({"ok": true, "result": result}));
    }

    /// Queues an `ok: false` reply with an error code and description.
    pub fn error(&self, code: i64, description: &str) {
        self.reply(
            code.try_into().unwrap_or(500),
            &serde_json::json!({"ok": false, "error_code": code, "description": description}),
        );
    }

    /// Queues a 429 with `retry_after`.
    pub fn too_many(&self, retry_after: Value) {
        self.reply(
            429,
            &serde_json::json!({"ok": false, "error_code": 429, "description": "Too Many Requests: retry later",
                                 "parameters": {"retry_after": retry_after}}),
        );
    }

    /// Queues a raw body (for "the reply is not JSON").
    pub fn raw(&self, status: u16, body: &[u8]) {
        self.st()
            .steps
            .push_back(Step::Reply(status, body.to_vec()));
    }

    /// Queues a transport failure.
    pub fn fail(&self, kind: NetworkKind) {
        self.st().steps.push_back(Step::Fail(kind));
    }

    /// Queues a download step.
    pub fn download_step(&self, step: DownloadStep) {
        self.st().downloads.push_back(step);
    }

    /// Every request made so far.
    #[must_use]
    pub fn requests(&self) -> Vec<HttpRequest> {
        self.st().requests.clone()
    }

    /// Every request body that was JSON, parsed, with the method name from its path.
    #[must_use]
    pub fn calls(&self) -> Vec<(String, Value)> {
        self.requests()
            .iter()
            .map(|r| {
                let method = r.path.rsplit('/').next().unwrap_or_default().to_owned();
                (
                    method,
                    serde_json::from_slice(&r.body).unwrap_or(Value::Null),
                )
            })
            .collect()
    }

    /// The paths asked for by downloads.
    #[must_use]
    pub fn download_paths(&self) -> Vec<String> {
        self.st().download_paths.clone()
    }

    /// Steps not used yet.
    #[must_use]
    pub fn pending(&self) -> usize {
        self.st().steps.len()
    }
}

impl Http for ScriptedHttp {
    fn post<'a>(&'a self, req: HttpRequest) -> Fut<'a, Result<HttpResponse, TransportError>> {
        Box::pin(async move {
            let step = {
                let mut st = self.st();
                st.requests.push(req);
                st.steps.pop_front()
            };
            match step {
                Some(Step::Reply(status, body)) => Ok(HttpResponse { status, body }),
                Some(Step::Fail(kind)) => Err(TransportError(kind)),
                None => Err(TransportError(NetworkKind::Connect)),
            }
        })
    }

    fn download<'a>(
        &'a self,
        path: String,
        dest: &'a Path,
        _idle: Duration,
    ) -> Fut<'a, Result<u16, DownloadError>> {
        Box::pin(async move {
            let step = {
                let mut st = self.st();
                st.download_paths.push(path);
                st.downloads.pop_front()
            };
            match step {
                Some(DownloadStep::Reply(status, bytes)) => {
                    if status == 200 {
                        std::fs::write(dest, bytes)
                            .map_err(|e| DownloadError::Io(e.to_string()))?;
                    }
                    Ok(status)
                }
                Some(DownloadStep::BreakAfter(bytes)) => {
                    std::fs::write(dest, bytes).map_err(|e| DownloadError::Io(e.to_string()))?;
                    Err(DownloadError::Transport(TransportError(
                        NetworkKind::Closed,
                    )))
                }
                Some(DownloadStep::Fail(kind)) => {
                    Err(DownloadError::Transport(TransportError(kind)))
                }
                None => Err(DownloadError::Transport(TransportError(
                    NetworkKind::Connect,
                ))),
            }
        })
    }
}
