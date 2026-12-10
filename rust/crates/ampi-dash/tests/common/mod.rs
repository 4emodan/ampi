//! A fake tools daemon on a real `UnixListener` speaking the framing, and an in-process client of the router.
#![allow(dead_code, clippy::unwrap_used, clippy::expect_used)]

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use ampi_dash::app::{App, router};
use axum::Router;
use axum::body::Body;
use http::{Method, Request, StatusCode};
use scraper::{Html, Selector};
use serde_json::{Value, json};
use tokio::io::{AsyncWriteExt, BufReader};
use tokio::net::UnixListener;
use tower::ServiceExt;
use unix_rpc::Limits;
use unix_rpc::frame::r#async::{read_request, write_reply};

pub const HOST: &str = "ampi.test";
pub const URL: &str = "https://ampi.test";
pub const SESSION: &str = "Aa1_-Aa1_-Aa1_-Aa1_-Aa1_-Aa1_-Aa1_-Aa1_-Aa1";
pub const KEY: &str = "KKKey-_KKKey-_KKKey-_KKKey-_KKKey-_KKKey-_K";
pub const CORPUS: [&str; 2] = [
    "<script>alert(1)</script> [x](javascript:alert(1)) a|b\n**bold** & `code`",
    "<img src=x onerror=alert(1)>",
];

pub enum Reply {
    Json(Value),
    /// Close without a reply.
    Close,
    /// Answer after this long.
    Late(Duration, Value),
}

pub struct Fake {
    pub path: PathBuf,
    pub seen: Arc<Mutex<Vec<Value>>>,
    task: tokio::task::JoinHandle<()>,
}

static COUNTER: AtomicUsize = AtomicUsize::new(0);

fn limits() -> Limits {
    Limits {
        max_request: 1 << 20,
        max_reply: 4 << 20,
        connect_timeout: Duration::from_secs(5),
        request_timeout: Duration::from_secs(5),
        reply_timeout: Duration::from_secs(5),
        write_timeout: Duration::from_secs(5),
    }
}

impl Fake {
    pub fn start(f: impl Fn(&Value) -> Reply + Send + Sync + 'static) -> Fake {
        let path = std::env::temp_dir().join(format!(
            "ampi-dash-test-{}-{}.sock",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::SeqCst)
        ));
        let _ = std::fs::remove_file(&path);
        let listener = UnixListener::bind(&path).unwrap();
        let seen = Arc::new(Mutex::new(Vec::new()));
        let f = Arc::new(f);
        let log = seen.clone();
        let task = tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let (f, log) = (f.clone(), log.clone());
                tokio::spawn(async move {
                    let (r, mut w) = stream.into_split();
                    let mut r = BufReader::new(r);
                    let Ok(req) = read_request(&mut r, &limits()).await else {
                        return;
                    };
                    log.lock().unwrap().push(req.clone());
                    match f(&req) {
                        Reply::Json(v) => {
                            let _ = write_reply(&mut w, &v, &limits()).await;
                        }
                        Reply::Late(d, v) => {
                            tokio::time::sleep(d).await;
                            let _ = write_reply(&mut w, &v, &limits()).await;
                        }
                        Reply::Close => {}
                    }
                    let _ = w.shutdown().await;
                });
            }
        });
        Fake { path, seen, task }
    }

    pub fn requests(&self) -> Vec<Value> {
        self.seen.lock().unwrap().clone()
    }

    pub fn cmds(&self) -> Vec<String> {
        self.requests()
            .iter()
            .map(|r| r["cmd"].as_str().unwrap_or("").to_string())
            .collect()
    }

    pub fn clear(&self) {
        self.seen.lock().unwrap().clear();
    }

    /// The listener goes away; the socket file stays, so connecting is refused.
    pub async fn stop(&self) {
        self.task.abort();
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

impl Drop for Fake {
    fn drop(&mut self) {
        self.task.abort();
        let _ = std::fs::remove_file(&self.path);
    }
}

pub struct Resp {
    pub status: StatusCode,
    pub headers: http::HeaderMap,
    pub body: String,
}

impl Resp {
    pub fn doc(&self) -> Html {
        Html::parse_document(&self.body)
    }

    pub fn header(&self, name: &str) -> &str {
        self.headers
            .get(name)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
    }

    pub fn location(&self) -> &str {
        self.header("location")
    }

    pub fn cookies(&self) -> Vec<String> {
        self.headers
            .get_all("set-cookie")
            .iter()
            .filter_map(|v| v.to_str().ok())
            .map(String::from)
            .collect()
    }
}

pub struct Site {
    pub router: Router,
    pub fake: Fake,
    token: Mutex<Option<String>>,
}

pub fn sel(s: &str) -> Selector {
    Selector::parse(s).unwrap()
}

impl Site {
    pub fn new(f: impl Fn(&Value) -> Reply + Send + Sync + 'static) -> Site {
        Site::with(f, |a| a)
    }

    pub fn with(
        f: impl Fn(&Value) -> Reply + Send + Sync + 'static,
        tune: impl FnOnce(App) -> App,
    ) -> Site {
        let fake = Fake::start(f);
        let app = tune(
            App::new(URL, fake.path.clone())
                .unwrap()
                .with_clock(|| 1_765_115_100.0),
        );
        Site {
            router: router(Arc::new(app)),
            fake,
            token: Mutex::new(None),
        }
    }

    pub async fn send(
        &self,
        method: Method,
        target: &str,
        headers: &[(&str, &str)],
        body: Vec<u8>,
    ) -> Resp {
        let mut b = Request::builder().method(method).uri(target);
        for (k, v) in headers {
            b = b.header(*k, *v);
        }
        let res = self
            .router
            .clone()
            .oneshot(b.body(Body::from(body)).unwrap())
            .await
            .unwrap();
        let (parts, body) = res.into_parts();
        let bytes = axum::body::to_bytes(body, 8 << 20).await.unwrap();
        Resp {
            status: parts.status,
            headers: parts.headers,
            body: String::from_utf8_lossy(&bytes).into_owned(),
        }
    }

    pub fn cookie() -> String {
        format!("__Host-ampi={SESSION}")
    }

    /// A signed-in GET.
    pub async fn get(&self, target: &str) -> Resp {
        let c = Site::cookie();
        self.send(
            Method::GET,
            target,
            &[("host", HOST), ("cookie", &c)],
            vec![],
        )
        .await
    }

    pub async fn get_with(&self, target: &str, extra: &[(&str, &str)]) -> Resp {
        let mut h = if extra.iter().any(|(k, _)| *k == "host") {
            vec![]
        } else {
            vec![("host", HOST)]
        };
        h.extend_from_slice(extra);
        self.send(Method::GET, target, &h, vec![]).await
    }

    /// The CSRF token of the signed-in session, read off the page like a browser would (one `hub.home` call, forgotten).
    pub async fn token(&self) -> String {
        if let Some(t) = self.token.lock().unwrap().clone() {
            return t;
        }
        let page = self.get("/").await;
        let t = page
            .doc()
            .select(&sel("input[name=csrf]"))
            .next()
            .and_then(|e| e.value().attr("value").map(String::from))
            .expect("a csrf field on Pulse");
        *self.token.lock().unwrap() = Some(t.clone());
        self.fake.clear();
        t
    }

    pub async fn post_raw(&self, target: &str, headers: &[(&str, &str)], body: &str) -> Resp {
        let len = body.len().to_string();
        let mut h = vec![
            ("host", HOST),
            ("origin", URL),
            ("content-type", "application/x-www-form-urlencoded"),
            ("content-length", &len),
        ];
        h.extend_from_slice(headers);
        self.send(Method::POST, target, &h, body.as_bytes().to_vec())
            .await
    }

    /// A signed-in form post with a valid token.
    pub async fn post(&self, target: &str, fields: &[(&str, &str)]) -> Resp {
        let t = self.token().await;
        let mut all = vec![("csrf", t.as_str())];
        all.extend_from_slice(fields);
        let body = serde_urlencoded::to_string(&all).unwrap();
        let c = Site::cookie();
        self.post_raw(target, &[("cookie", &c)], &body).await
    }
}

/// `{"ok": true, ...}`
pub fn ok(v: Value) -> Reply {
    let mut v = v;
    v["ok"] = json!(true);
    Reply::Json(v)
}

pub fn err(text: &str) -> Reply {
    Reply::Json(json!({"ok": false, "error": text}))
}

fn action(t: &str) -> Value {
    json!({"id": 41, "name": t, "op": t, "status": "done", "at": 1_765_115_000.0, "items": 2, "approval_id": null,
           "label": t, "args_summary": t, "result": t, "detail": [t]})
}

pub fn watcher(scope: &str, t: &str) -> Value {
    json!({"scope": scope, "name": t, "status": "paused", "risk": t, "mode": "x", "last": 1_765_115_000.0, "deliver_waiting": "", "resume_waiting": false,
           "deliver": "topic:p/private/12", "limits": {"runs_per_day": 10, "llm_calls_per_day": 5, "actions_per_day": 20}, "description": t,
           "actions_today": 1, "triggers": [t], "tools": [t], "grants": [{"op": t, "step": "s", "route": {"a": t, "b": null, "c": 3}}]})
}

pub fn ops(n: usize, prefix: &str) -> Vec<Value> {
    (0..n)
        .map(|i| json!({"op": format!("{prefix}.op{i:03}"), "mode": "default", "modes": ["off", "ask", "default", "report"], "write": i % 2 == 0, "now": null,
                        "label": format!("Op {i}"), "rule": "reads freely"}))
        .collect()
}

/// A full daemon whose every text field is `t`, and whose scopes are `scope` (a watcher) and a topic.
pub fn daemon(t: &str, scope: &str) -> impl Fn(&Value) -> Reply + Send + Sync + 'static {
    let (t, scope) = (t.to_string(), scope.to_string());
    move |req: &Value| {
        let t = t.as_str();
        match req["cmd"].as_str().unwrap_or("") {
            "web.login" => ok(json!({"session": SESSION})),
            "web.logout" => ok(json!({})),
            "hub.home" => ok(
                json!({"pending": [{"id": 7, "at": 1_765_115_000.0, "expires": 1_765_116_800.0, "kind": "chat", "summary": t}],
                "stopped": false, "changes": "default", "watchers": [{"scope": scope, "name": t, "status": "failing", "actions_today": 3, "last": 1_765_115_000.0}],
                "today": {"done": 5, "failed": 1}, "recent": [action(t)]}),
            ),
            "hub.request" => ok(
                json!({"id": req["id"], "at": 1_765_115_000.0, "expires": 1_765_116_800.0, "kind": "watch.activate", "status": "pending", "summary": t,
                "reason": t, "result": t, "buttons": [{"key": "all", "label": "Turn on and allow all", "confirm": true},
                {"key": "ask", "label": "Turn on, ask each time", "confirm": false}, {"key": "reject", "label": "Reject", "confirm": false}]}),
            ),
            "hub.decide" => ok(json!({"status": "done", "text": t})),
            "hub.watchers" => ok(json!({"watchers": [watcher(&scope, t)]})),
            "hub.topics" => ok(
                json!({"topics": [{"scope": "topic:p/private/12", "title": t, "where": t, "role": t, "seen": 1_765_115_000.0, "set": 0,
                "changes": "off", "off": [t], "watchers": [t], "private": true, "waiting": {"role": t}},
                {"scope": "topic:p/private/13", "title": "", "where": t, "role": "", "seen": null, "set": 0, "changes": "default", "off": [], "watchers": [],
                 "private": true, "waiting": {}}]}),
            ),
            "hub.info" => ok(json!({"entries": [
                {"name": "me", "type": "person", "rev": "r1", "default": false, "search": false, "revealable": true,
                 "fields": {"name": t, "email": "a@b.example", "phone": "", "birthday": ""}},
                {"name": "home", "type": "place", "rev": "r2", "default": false, "search": true, "revealable": false,
                 "fields": {"company": t, "line1": t, "city": t, "country": "FI", "location": "1,2", "timezone": "Europe/Helsinki"}},
                {"name": "card-main", "type": "card", "rev": "r3", "default": true, "search": false, "revealable": false,
                 "fields": {"label": t, "number": "Visa •••• 4242", "exp": "12/39", "holder": t}},
                {"name": t, "type": "note", "rev": "r4", "default": false, "search": false, "revealable": true, "fields": {"text": t}}]})),
            "hub.infosave" => ok(json!({"changed": 1, "entry": req["name"], "lost": false})),
            "hub.given" => ok(
                json!({"given": [{"kind": "telegram", "key": [-1_001_234_567_890_i64, t], "what": t, "until": 1_765_116_000.0},
                {"kind": "site", "key": [t, t], "what": t, "until": null}, {"kind": "watcher", "key": [5], "what": t, "until": null}]}),
            ),
            "hub.phone" => ok(json!({"configured": true, "default": "ask", "apps": [
                {"app": "com.a.b", "label": t, "system": false, "mode": "read", "explicit": true, "from": "hub", "never": false, "note": t},
                {"app": "com.never.x", "label": "", "system": true, "mode": "off", "explicit": false, "from": "box", "never": true, "note": ""}],
                "waiting": {"*": "full"}, "confirm_on_phone": true, "guard": [t], "known": false})),
            "hub.overview" => {
                ok(json!({"sections": [{"title": t, "rows": [{"what": t, "now": t, "where": t}]}]}))
            }
            "hub.abilities" => ok(
                json!({"scope": req["scope"], "changes": "default", "waiting": {"gmail.op001": "ask"}, "adapters": [
                {"adapter": "gmail", "name": t, "mode": "default", "modes": ["off", "ask", "default"], "ops": ops(3, "gmail"), "never": [t]},
                {"adapter": "web", "name": "Web", "mode": "off", "modes": ["off", "default"], "ops": [], "never": []}]}),
            ),
            "hub.activity" => ok(
                json!({"watchers": [action(t)], "chat": [{"id": 3, "at": 1_765_115_000.0, "status": "pending", "kind": "chat", "summary": t}],
                "changes": [{"at": 1_765_115_000.0, "scope": t, "op": t, "old": t, "new": t, "how": t}], "pending": []}),
            ),
            _ => ok(json!({"changed": 1, "approval": null})),
        }
    }
}

pub fn plain_daemon() -> impl Fn(&Value) -> Reply + Send + Sync + 'static {
    daemon("Quiet text", "watcher:p/w1")
}

pub fn text_of(doc: &Html) -> String {
    doc.root_element().text().collect::<String>()
}

/// The parsed-HTML rule of the plan: no script, no style element, no style attribute (and no event handler).
pub fn assert_clean(what: &str, r: &Resp) {
    let ctype = r.header("content-type");
    if !ctype.starts_with("text/html") {
        return;
    }
    let doc = r.doc();
    for bad in [
        "script",
        "style",
        "[style]",
        "base",
        "iframe",
        "object",
        "embed",
        "img",
        "svg",
        "meta[http-equiv]",
    ] {
        assert!(
            doc.select(&sel(bad)).next().is_none(),
            "{what}: `{bad}` in the page"
        );
    }
    for el in doc
        .root_element()
        .descendants()
        .filter_map(scraper::ElementRef::wrap)
    {
        for (name, value) in el.value().attrs() {
            assert!(!name.starts_with("on"), "{what}: event attribute {name}");
            if matches!(name, "href" | "action" | "src") {
                assert!(
                    !value.trim().to_ascii_lowercase().starts_with("javascript:"),
                    "{what}: {name}={value}"
                );
            }
        }
    }
}

pub fn assert_headers(what: &str, r: &Resp) {
    let csp = r.header("content-security-policy");
    assert!(
        csp.contains("default-src 'none'") && csp.contains("frame-ancestors 'none'"),
        "{what}: CSP {csp:?}"
    );
    assert!(!csp.contains("script-src"), "{what}: script allowed");
    assert!(
        r.header("cache-control").contains("no-store"),
        "{what}: cache-control"
    );
    assert_eq!(r.header("x-frame-options"), "DENY", "{what}");
    assert_eq!(r.header("x-content-type-options"), "nosniff", "{what}");
    assert_eq!(r.header("referrer-policy"), "same-origin", "{what}");
}
