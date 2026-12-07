//! The Telegram Bot API client: `src/assistant_bridge/telegram.py` (`TelegramAPI`), method for method.
//!
//! [`Api::call`] is `TelegramAPI.call` (`telegram.py:36-74`) with the retry schedule of the design (6.3),
//! reproduced exactly:
//!
//! | case | behaviour |
//! |---|---|
//! | transport error or a reply that is not JSON | attempt `n` waits `min(2**n, 30)` s; the last attempt fails with `network error` |
//! | `parameters.retry_after` (a 429) | sleeps that many seconds (uncapped), same request, if another attempt is left |
//! | `error_code >= 500` | like a transport error, if another attempt is left |
//! | any other `ok: false` | fails at once with the description |
//!
//! Attempts and timeouts per method are Python's: 5 attempts and 30 s by default; `getUpdates` 1 attempt and
//! `timeout + 15` s; `answerCallbackQuery`, `sendChatAction`, `setMessageReaction` and `sendFile` 1 attempt;
//! `deleteMessage` 2; `sendFile` 300 s; downloads 120 s into `<name>.part`, then renamed.
//!
//! The token is in the URL path and **never** in an error: see [`error`]. Time goes through a [`Clock`]; the HTTP
//! layer is the [`Http`] trait, so every row above is tested in virtual time against a script ([`testing`]).

pub mod clock;
pub mod error;
pub mod http;
pub mod multipart;
pub mod testing;

use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{Map, Value, json};

pub use clock::{Clock, ManualClock, TokioClock};
pub use error::{ApiError, NetworkKind};
pub use http::{
    BuildError, DownloadError, Http, HttpRequest, HttpResponse, HyperHttp, Roots, TransportError,
};
pub use multipart::FilePart;

/// Request parameters, in the order they are sent.
pub type Params = Map<String, Value>;

/// `call`'s default timeout (`telegram.py:41`).
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(30);
/// `call`'s default number of attempts (`telegram.py:42`).
pub const DEFAULT_ATTEMPTS: u32 = 5;
/// `getUpdates` long-poll seconds (`telegram.py:81`); the request timeout is this plus 15.
pub const POLL_SECONDS: u32 = 50;

/// A Bot API client for one bot token.
pub struct Api {
    token: String,
    http: Arc<dyn Http>,
    clock: Arc<dyn Clock>,
}

/// Python's truthiness of a JSON value.
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `float(retry_after)` for a truthy value; `None` for what Python would refuse (not reachable from Telegram).
fn retry_after_of(v: &Value) -> Option<f64> {
    if !truthy(v) {
        return None;
    }
    match v {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.trim().parse::<f64>().ok(),
        Value::Bool(_) => Some(1.0),
        _ => None,
    }
}

/// `min(2**attempt, 30)` seconds (`telegram.py:60, 71`).
fn backoff(attempt: u32) -> Duration {
    Duration::from_secs(2u64.saturating_pow(attempt).min(30))
}

/// A sleep of `secs` seconds from Telegram, without the panics of `Duration::from_secs_f64`.
fn seconds(secs: f64) -> Duration {
    if secs.is_finite() && secs > 0.0 {
        Duration::from_secs_f64(secs.min(1.0e9))
    } else {
        Duration::ZERO
    }
}

/// `str(v)` of a form field (`telegram.py:50`): strings as they are, dicts and lists as JSON text, the rest as
/// Python's `str`.
fn field_text(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Number(n) => match (n.as_i64(), n.as_u64(), n.as_f64()) {
            (Some(i), _, _) => i.to_string(),
            (_, Some(u), _) => u.to_string(),
            (_, _, Some(f)) => pyjson::float::repr(f),
            _ => n.to_string(),
        },
        other => other.to_string(),
    }
}

impl Api {
    /// A client; `http` talks to the server, `clock` sleeps between attempts.
    #[must_use]
    pub fn new(token: impl Into<String>, http: Arc<dyn Http>, clock: Arc<dyn Clock>) -> Self {
        Self {
            token: token.into(),
            http,
            clock,
        }
    }

    /// The token with `<token>` for it, for text that may echo the request (descriptions).
    fn redact(&self, s: &str) -> String {
        if self.token.is_empty() {
            s.to_owned()
        } else {
            s.replace(&self.token, "<token>")
        }
    }

    fn network(method: &str, kind: NetworkKind) -> ApiError {
        ApiError::Network {
            method: method.to_owned(),
            kind,
        }
    }

    /// `TelegramAPI.call` (`telegram.py:36-74`). `params` entries that are JSON `null` are dropped (Python drops
    /// `None`). With a `file` the request is multipart: the params as text fields, then the file.
    ///
    /// # Errors
    /// [`ApiError`] as described in the module documentation.
    pub async fn call(
        &self,
        method: &str,
        params: Params,
        file: Option<FilePart>,
        timeout: Duration,
        attempts: u32,
    ) -> Result<Value, ApiError> {
        let path = format!("/bot{}/{}", self.token, method);
        let params: Params = params.into_iter().filter(|(_, v)| !v.is_null()).collect();
        let (content_type, body) = match &file {
            Some(f) => {
                let fields: Vec<(String, String)> = params
                    .iter()
                    .map(|(k, v)| (k.clone(), field_text(v)))
                    .collect();
                let m = multipart::build(&fields, f);
                (m.content_type, m.body)
            }
            None => (
                "application/json".to_owned(),
                serde_json::to_vec(&Value::Object(params)).unwrap_or_default(),
            ),
        };
        for attempt in 1..=attempts {
            let reply = self
                .http
                .post(HttpRequest {
                    path: path.clone(),
                    content_type: content_type.clone(),
                    body: body.clone(),
                    timeout,
                })
                .await;
            let payload = match reply {
                Ok(r) => serde_json::from_slice::<Value>(&r.body)
                    .map_err(|_| TransportError(NetworkKind::NotJson)),
                Err(e) => Err(e),
            };
            let payload = match payload {
                Ok(p) => p,
                Err(TransportError(kind)) => {
                    if attempt == attempts {
                        return Err(Self::network(method, kind));
                    }
                    log::debug!("{method}: {}, trying again", kind.text());
                    self.clock.sleep(backoff(attempt)).await;
                    continue;
                }
            };
            let Value::Object(obj) = payload else {
                // Python's `payload.get` would raise `AttributeError` here
                return Err(Self::network(method, NetworkKind::NotJson));
            };
            if obj.get("ok").is_some_and(truthy) {
                return Ok(obj.get("result").cloned().unwrap_or(Value::Null));
            }
            let retry_after = obj
                .get("parameters")
                .and_then(|p| p.get("retry_after"))
                .and_then(retry_after_of);
            let code_value = obj.get("error_code");
            let code = code_value.and_then(Value::as_i64);
            if let Some(secs) = retry_after
                && attempt < attempts
            {
                self.clock.sleep(seconds(secs)).await;
                continue;
            }
            if code.is_some_and(|c| c >= 500) && attempt < attempts {
                self.clock.sleep(backoff(attempt)).await;
                continue;
            }
            let description = match obj.get("description") {
                None => "unknown error".to_owned(),
                Some(Value::String(s)) => self.redact(s),
                Some(other) => self.redact(&other.to_string()),
            };
            return Err(ApiError::Api {
                method: method.to_owned(),
                code,
                description,
                retry_after,
            });
        }
        Err(ApiError::Api {
            method: method.to_owned(),
            code: None,
            description: "gave up after retries".to_owned(),
            retry_after: None,
        })
    }

    async fn simple(&self, method: &str, params: Params) -> Result<Value, ApiError> {
        self.call(method, params, None, DEFAULT_TIMEOUT, DEFAULT_ATTEMPTS)
            .await
    }

    // --- methods used by the bridge (telegram.py:76-183) ------------------------------------------------------

    /// `get_me` (`getMe`).
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn get_me(&self) -> Result<Value, ApiError> {
        self.simple("getMe", Params::new()).await
    }

    /// `get_updates`: one attempt, `timeout + 15` s, only `message` and `callback_query` updates.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn get_updates(&self, offset: Option<i64>, timeout: u32) -> Result<Value, ApiError> {
        let mut p = Params::new();
        p.insert("offset".into(), offset.map_or(Value::Null, Value::from));
        p.insert("timeout".into(), json!(timeout));
        p.insert(
            "allowed_updates".into(),
            json!(["message", "callback_query"]),
        );
        self.call(
            "getUpdates",
            p,
            None,
            Duration::from_secs(u64::from(timeout) + 15),
            1,
        )
        .await
    }

    /// `set_my_commands`: `commands` are `{"command", "description"}` objects.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn set_my_commands(&self, commands: Vec<Value>) -> Result<(), ApiError> {
        let mut p = Params::new();
        p.insert("commands".into(), Value::Array(commands));
        self.simple("setMyCommands", p).await.map(|_| ())
    }

    /// `send_message`: `thread_id` 0 or `None` is no thread (`thread_id or None`); preview off.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn send_message(
        &self,
        chat_id: i64,
        text: &str,
        thread_id: Option<i64>,
        parse_mode: Option<&str>,
    ) -> Result<Value, ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert("text".into(), json!(text));
        p.insert(
            "message_thread_id".into(),
            thread_id
                .filter(|t| *t != 0)
                .map_or(Value::Null, Value::from),
        );
        p.insert(
            "parse_mode".into(),
            parse_mode.map_or(Value::Null, Value::from),
        );
        p.insert("link_preview_options".into(), json!({"is_disabled": true}));
        self.simple("sendMessage", p).await
    }

    /// `send_buttons`: one message with an inline keyboard (`rows` of `{"text", "callback_data"}`), plain text unless
    /// `parse_mode` is given.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn send_buttons(
        &self,
        chat_id: i64,
        text: &str,
        rows: Vec<Vec<Value>>,
        parse_mode: Option<&str>,
        thread_id: Option<i64>,
    ) -> Result<Value, ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert("text".into(), json!(text));
        if let Some(pm) = parse_mode.filter(|s| !s.is_empty()) {
            p.insert("parse_mode".into(), json!(pm));
        }
        if let Some(t) = thread_id.filter(|t| *t != 0) {
            p.insert("message_thread_id".into(), json!(t));
        }
        p.insert("reply_markup".into(), json!({ "inline_keyboard": rows }));
        p.insert("link_preview_options".into(), json!({"is_disabled": true}));
        self.simple("sendMessage", p).await
    }

    /// `edit_message_text`: replaces the text and removes the buttons; `entities` only if not empty.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn edit_message_text(
        &self,
        chat_id: i64,
        message_id: i64,
        text: &str,
        entities: Option<Vec<Value>>,
    ) -> Result<(), ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert("message_id".into(), json!(message_id));
        p.insert("text".into(), json!(text));
        if let Some(e) = entities.filter(|e| !e.is_empty()) {
            p.insert("entities".into(), Value::Array(e));
        }
        p.insert("link_preview_options".into(), json!({"is_disabled": true}));
        self.simple("editMessageText", p).await.map(|_| ())
    }

    /// `answer_callback_query`: one attempt.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn answer_callback_query(
        &self,
        id: &str,
        text: Option<&str>,
    ) -> Result<(), ApiError> {
        let mut p = Params::new();
        p.insert("callback_query_id".into(), json!(id));
        p.insert("text".into(), text.map_or(Value::Null, Value::from));
        self.call("answerCallbackQuery", p, None, DEFAULT_TIMEOUT, 1)
            .await
            .map(|_| ())
    }

    /// `send_chat_action`: one attempt.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn send_chat_action(
        &self,
        chat_id: i64,
        action: &str,
        thread_id: Option<i64>,
    ) -> Result<(), ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert("action".into(), json!(action));
        p.insert(
            "message_thread_id".into(),
            thread_id
                .filter(|t| *t != 0)
                .map_or(Value::Null, Value::from),
        );
        self.call("sendChatAction", p, None, DEFAULT_TIMEOUT, 1)
            .await
            .map(|_| ())
    }

    /// `set_message_reaction`: one emoji of Telegram's list, or `""` for none; one attempt.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn set_message_reaction(
        &self,
        chat_id: i64,
        message_id: i64,
        emoji: &str,
    ) -> Result<(), ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert("message_id".into(), json!(message_id));
        p.insert(
            "reaction".into(),
            if emoji.is_empty() {
                json!([])
            } else {
                json!([{"type": "emoji", "emoji": emoji}])
            },
        );
        self.call("setMessageReaction", p, None, DEFAULT_TIMEOUT, 1)
            .await
            .map(|_| ())
    }

    /// `delete_message`: two attempts.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn delete_message(&self, chat_id: i64, message_id: i64) -> Result<(), ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert("message_id".into(), json!(message_id));
        self.call("deleteMessage", p, None, DEFAULT_TIMEOUT, 2)
            .await
            .map(|_| ())
    }

    /// `create_forum_topic`: the name is cut to 128 code points (`name[:128]`).
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn create_forum_topic(&self, chat_id: i64, name: &str) -> Result<Value, ApiError> {
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert(
            "name".into(),
            json!(name.chars().take(128).collect::<String>()),
        );
        self.simple("createForumTopic", p).await
    }

    /// `get_file`.
    ///
    /// # Errors
    /// As [`Api::call`].
    pub async fn get_file(&self, file_id: &str) -> Result<Value, ApiError> {
        let mut p = Params::new();
        p.insert("file_id".into(), json!(file_id));
        self.simple("getFile", p).await
    }

    /// `download_file` (`telegram.py:155-170`): to `<dest>.part` (the parent directories are made), 120 s, then
    /// renamed over `dest`; the `.part` file is removed on every failure. Any status but 200 is
    /// `download: HTTP <status>`.
    ///
    /// # Errors
    /// [`ApiError::Api`] for a status, [`ApiError::Network`] for the network, [`ApiError::Io`] for the disk.
    pub async fn download_file(&self, file_path: &str, dest: &Path) -> Result<(), ApiError> {
        let io = |e: std::io::Error| ApiError::Io {
            method: "download".to_owned(),
            what: e.to_string(),
        };
        if let Some(parent) = dest.parent() {
            std::fs::create_dir_all(parent).map_err(io)?;
        }
        let mut name = dest.file_name().unwrap_or_default().to_os_string();
        name.push(".part");
        let tmp = dest.with_file_name(name);
        let path = format!("/file/bot{}/{}", self.token, file_path);
        let result = match self
            .http
            .download(path, &tmp, Duration::from_secs(120))
            .await
        {
            Ok(200) => std::fs::rename(&tmp, dest).map_err(|e| ApiError::Io {
                method: "download".to_owned(),
                what: e.to_string(),
            }),
            Ok(status) => Err(ApiError::Api {
                method: "download".to_owned(),
                code: None,
                description: format!("HTTP {status}"),
                retry_after: None,
            }),
            Err(DownloadError::Transport(TransportError(kind))) => {
                Err(Self::network("download", kind))
            }
            Err(DownloadError::Io(what)) => Err(ApiError::Io {
                method: "download".to_owned(),
                what,
            }),
        };
        // `finally: tmp.unlink(missing_ok=True)`
        let _ = std::fs::remove_file(&tmp);
        result
    }

    /// `send_file` (`telegram.py:172-183`): `sendPhoto` with the field `photo` or `sendDocument` with `document`,
    /// multipart, 300 s, one attempt.
    ///
    /// # Errors
    /// As [`Api::call`]; [`ApiError::Io`] if the file cannot be read.
    pub async fn send_file(
        &self,
        chat_id: i64,
        path: &Path,
        thread_id: Option<i64>,
        as_photo: bool,
    ) -> Result<Value, ApiError> {
        let (method, field) = if as_photo {
            ("sendPhoto", "photo")
        } else {
            ("sendDocument", "document")
        };
        let bytes = std::fs::read(path).map_err(|e| ApiError::Io {
            method: method.to_owned(),
            what: e.to_string(),
        })?;
        let filename = path
            .file_name()
            .map_or_else(String::new, |n| n.to_string_lossy().into_owned());
        let mut p = Params::new();
        p.insert("chat_id".into(), json!(chat_id));
        p.insert(
            "message_thread_id".into(),
            thread_id
                .filter(|t| *t != 0)
                .map_or(Value::Null, Value::from),
        );
        self.call(
            method,
            p,
            Some(FilePart {
                field: field.to_owned(),
                filename,
                bytes,
            }),
            Duration::from_secs(300),
            1,
        )
        .await
    }
}
