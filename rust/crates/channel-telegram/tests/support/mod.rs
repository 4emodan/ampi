//! An in-process fake Telegram Bot API: a real HTTP/1.1 server on a loopback port (keep-alive, `Content-Length`), so the
//! channel is exercised through the real hyper client. It holds messages per conversation like Telegram does, rejects
//! what Telegram rejects (a gone thread, a message over 4096 UTF-16 units), and lets the test queue updates and script
//! a failure.
#![allow(
    dead_code,
    clippy::unwrap_used,
    clippy::expect_used,
    clippy::indexing_slicing
)]

use std::collections::{BTreeMap, HashSet, VecDeque};
use std::net::SocketAddr;
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

use serde_json::{Value, json};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

pub const TOKEN: &str = "777:fake-token";

#[derive(Clone, Debug)]
pub struct Msg {
    pub id: i64,
    pub chat: i64,
    pub thread: i64,
    pub text: String,
    pub rows: Vec<Vec<(String, String)>>,
    pub edited: bool,
}

#[derive(Default)]
struct St {
    msgs: Vec<Msg>,
    next_id: i64,
    updates: VecDeque<Value>,
    next_update: i64,
    fail_in: Option<usize>,
    gone: HashSet<(i64, i64)>,
    next_thread: i64,
    calls: Vec<(String, Value)>,
    connections: usize,
    answered: Vec<(String, Option<String>)>,
    files: BTreeMap<String, Vec<u8>>,
}

#[derive(Clone)]
pub struct FakeBot {
    pub addr: SocketAddr,
    st: Arc<Mutex<St>>,
}

fn utf16(s: &str) -> usize {
    s.encode_utf16().count()
}

/// What Telegram shows of HTML: the tags gone, the entities decoded.
fn shown(html: &str) -> String {
    let mut out = String::new();
    let mut rest = html;
    while let Some(i) = rest.find('<') {
        out.push_str(&rest[..i]);
        match rest[i..].find('>') {
            Some(j) => rest = &rest[i + j + 1..],
            None => {
                out.push_str(&rest[i..]);
                rest = "";
            }
        }
    }
    out.push_str(rest);
    out.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&amp;", "&")
}

impl FakeBot {
    pub async fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let st = Arc::new(Mutex::new(St {
            next_id: 100,
            next_update: 1,
            next_thread: 50,
            ..St::default()
        }));
        let me = Self {
            addr,
            st: st.clone(),
        };
        tokio::spawn(async move {
            loop {
                let Ok((sock, _)) = listener.accept().await else {
                    return;
                };
                st.lock().unwrap().connections += 1;
                let st = st.clone();
                tokio::spawn(serve(sock, st));
            }
        });
        me
    }

    pub fn url(&self) -> String {
        format!("http://{}", self.addr)
    }

    fn st(&self) -> std::sync::MutexGuard<'_, St> {
        self.st.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn connections(&self) -> usize {
        self.st().connections
    }

    pub fn calls(&self) -> Vec<(String, Value)> {
        self.st().calls.clone()
    }

    pub fn answered(&self) -> Vec<(String, Option<String>)> {
        self.st().answered.clone()
    }

    pub fn messages(&self, chat: i64, thread: i64) -> Vec<Msg> {
        self.st()
            .msgs
            .iter()
            .filter(|m| m.chat == chat && m.thread == thread)
            .cloned()
            .collect()
    }

    pub fn find(&self, chat: i64, id: i64) -> Option<Msg> {
        self.st()
            .msgs
            .iter()
            .find(|m| m.chat == chat && m.id == id)
            .cloned()
    }

    /// After `ok` more successful sends the next `sendMessage` is answered 403.
    pub fn fail_after(&self, ok: usize) {
        self.st().fail_in = Some(ok);
    }

    pub fn mark_gone(&self, chat: i64, thread: i64) {
        self.st().gone.insert((chat, thread));
    }

    pub fn put_file(&self, path: &str, bytes: &[u8]) {
        self.st().files.insert(path.to_owned(), bytes.to_vec());
    }

    /// Queues an update (its `update_id` is filled in) and returns the id.
    pub fn push(&self, mut update: Value) -> i64 {
        let mut s = self.st();
        let id = s.next_update;
        s.next_update += 1;
        update["update_id"] = json!(id);
        s.updates.push_back(update);
        id
    }

    pub fn push_message(&self, from: i64, chat: i64, text: &str) -> i64 {
        let mid = {
            let mut s = self.st();
            s.next_id += 1;
            s.next_id
        };
        self.push(json!({"message": {"message_id": mid, "date": 1_700_000_000, "chat": {"id": chat, "type": "private"},
            "from": {"id": from, "is_bot": false, "first_name": "P"}, "text": text}}))
    }

    pub fn push_press(&self, from: i64, chat: i64, id: i64, data: &str) {
        let text = self.find(chat, id).map(|m| m.text).unwrap_or_default();
        self.push(json!({"callback_query": {"id": format!("cb{id}"), "from": {"id": from, "is_bot": false, "first_name": "P"},
            "data": data, "message": {"message_id": id, "date": 1_700_000_000, "chat": {"id": chat, "type": "private"}, "text": text}}}));
    }
}

async fn serve(mut sock: TcpStream, st: Arc<Mutex<St>>) {
    let mut buf: Vec<u8> = Vec::new();
    loop {
        // read one request
        let head_end = loop {
            if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                break i + 4;
            }
            let mut chunk = [0u8; 4096];
            match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => return,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
        };
        let head = String::from_utf8_lossy(&buf[..head_end]).into_owned();
        let len = head
            .lines()
            .find_map(|l| {
                l.to_ascii_lowercase()
                    .strip_prefix("content-length:")
                    .map(|v| v.trim().parse::<usize>().unwrap_or(0))
            })
            .unwrap_or(0);
        while buf.len() < head_end + len {
            let mut chunk = [0u8; 4096];
            match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => return,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
        }
        let body = buf[head_end..head_end + len].to_vec();
        buf.drain(..head_end + len);
        let first = head.lines().next().unwrap_or_default().to_owned();
        let mut parts = first.split(' ');
        let (verb, path) = (
            parts.next().unwrap_or_default().to_owned(),
            parts.next().unwrap_or_default().to_owned(),
        );
        let (status, ctype, payload) = if verb == "GET" {
            let key = path.splitn(4, '/').nth(3).unwrap_or_default().to_owned();
            match st.lock().unwrap().files.get(&key) {
                Some(b) => (200, "application/octet-stream", b.clone()),
                None => (404, "text/plain", b"not found".to_vec()),
            }
        } else {
            let method = path.rsplit('/').next().unwrap_or_default().to_owned();
            let params: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
            let (status, reply) = handle(&st, &method, params).await;
            (status, "application/json", reply.to_string().into_bytes())
        };
        let reason = if status == 200 { "OK" } else { "ERR" };
        let head = format!(
            "HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {}\r\n\r\n",
            payload.len()
        );
        if sock.write_all(head.as_bytes()).await.is_err() || sock.write_all(&payload).await.is_err()
        {
            return;
        }
    }
}

fn ok(result: Value) -> (u16, Value) {
    (200, json!({"ok": true, "result": result}))
}

fn err(code: u16, text: &str) -> (u16, Value) {
    (
        code,
        json!({"ok": false, "error_code": code, "description": text}),
    )
}

async fn handle(st: &Arc<Mutex<St>>, method: &str, p: Value) -> (u16, Value) {
    if method == "getUpdates" {
        let offset = p.get("offset").and_then(Value::as_i64).unwrap_or(0);
        for _ in 0..30 {
            {
                let mut s = st.lock().unwrap();
                s.updates
                    .retain(|u| u["update_id"].as_i64().unwrap_or(0) >= offset);
                if !s.updates.is_empty() {
                    let all: Vec<Value> = s.updates.iter().cloned().collect();
                    return ok(Value::Array(all));
                }
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        return ok(json!([]));
    }
    let mut s = st.lock().unwrap();
    s.calls.push((method.to_owned(), p.clone()));
    let chat = p.get("chat_id").and_then(Value::as_i64).unwrap_or(0);
    let thread = p
        .get("message_thread_id")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    match method {
        "getMe" => {
            ok(json!({"id": 777, "is_bot": true, "first_name": "Ampi", "username": "test_bot"}))
        }
        "setMyCommands" | "sendChatAction" | "setMessageReaction" => ok(json!(true)),
        "answerCallbackQuery" => {
            let id = p["callback_query_id"]
                .as_str()
                .unwrap_or_default()
                .to_owned();
            let text = p.get("text").and_then(Value::as_str).map(str::to_owned);
            s.answered.push((id, text));
            ok(json!(true))
        }
        "sendMessage" => {
            if let Some(n) = s.fail_in {
                if n == 0 {
                    s.fail_in = None;
                    return err(403, "Forbidden: bot was blocked by the user");
                }
                s.fail_in = Some(n - 1);
            }
            if thread != 0 && s.gone.contains(&(chat, thread)) {
                return err(400, "Bad Request: message thread not found");
            }
            let raw = p["text"].as_str().unwrap_or_default();
            let text = if p.get("parse_mode").and_then(Value::as_str) == Some("HTML") {
                if raw.matches('<').count() != raw.matches('>').count() {
                    return err(
                        400,
                        "Bad Request: can't parse entities: unsupported start tag",
                    );
                }
                shown(raw)
            } else {
                raw.to_owned()
            };
            if text.is_empty() {
                return err(400, "Bad Request: message text is empty");
            }
            if utf16(&text) > 4096 {
                return err(400, "Bad Request: message is too long");
            }
            let rows = p
                .pointer("/reply_markup/inline_keyboard")
                .and_then(Value::as_array)
                .map(|rows| {
                    rows.iter()
                        .map(|r| {
                            r.as_array()
                                .unwrap()
                                .iter()
                                .map(|b| {
                                    (
                                        b["text"].as_str().unwrap().to_owned(),
                                        b["callback_data"].as_str().unwrap().to_owned(),
                                    )
                                })
                                .collect()
                        })
                        .collect()
                })
                .unwrap_or_default();
            s.next_id += 1;
            let id = s.next_id;
            s.msgs.push(Msg {
                id,
                chat,
                thread,
                text: text.clone(),
                rows,
                edited: false,
            });
            ok(
                json!({"message_id": id, "date": 1_700_000_000, "chat": {"id": chat, "type": "private"}, "text": text}),
            )
        }
        "editMessageText" => {
            let id = p["message_id"].as_i64().unwrap_or(0);
            let text = p["text"].as_str().unwrap_or_default().to_owned();
            match s.msgs.iter_mut().find(|m| m.chat == chat && m.id == id) {
                Some(m) => {
                    m.text = text;
                    m.rows.clear();
                    m.edited = true;
                    ok(json!(true))
                }
                None => err(400, "Bad Request: message to edit not found"),
            }
        }
        "deleteMessage" => {
            let id = p["message_id"].as_i64().unwrap_or(0);
            let before = s.msgs.len();
            s.msgs.retain(|m| !(m.chat == chat && m.id == id));
            if s.msgs.len() == before {
                err(400, "Bad Request: message to delete not found")
            } else {
                ok(json!(true))
            }
        }
        "createForumTopic" => {
            s.next_thread += 1;
            ok(json!({"message_thread_id": s.next_thread, "name": p["name"], "icon_color": 0}))
        }
        "getFile" => {
            let id = p["file_id"].as_str().unwrap_or_default();
            ok(json!({"file_id": id, "file_path": format!("files/{id}")}))
        }
        _ => err(404, "Not Found"),
    }
}
