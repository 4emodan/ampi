//! Routes, checks and the mapping from forms to daemon requests (dash.py's, field whitelists and all).
//!
//! Order of every request: `Host`/`Origin`/`Sec-Fetch-Site` (the guard, a layer), then the cookie, then
//! for a POST the body (size, type, pairs, duplicates), then the CSRF token, and only then the daemon.
//! A POST is never retried: after a timeout the page says it may have happened.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::Router;
use axum::body::Body;
use axum::extract::{FromRequest, FromRequestParts, Request, State};
use axum::middleware::{Next, from_fn, from_fn_with_state};
use axum::response::Response;
use axum::routing::{get, post};
use http::header::{CONTENT_TYPE, LOCATION, SET_COOKIE};
use http::request::Parts;
use http::{HeaderValue, StatusCode};
use serde::de::DeserializeOwned;
use serde_json::{Map, Value, json};
use unix_rpc::{AskError, Limits};
use web_session::cookie::SessionCookie;
use web_session::csrf::Csrf;
use web_session::guard::{Access, Guard};
use web_session::headers::{Cache, Csp, security_headers};

use crate::model::{
    Abilities, Activity, AskedFor, Decided, Done, Given, Home, Info, InfoSaved, Login, MODES,
    Overview, PHONE_MODES, Phone, Scalar, Topics, Watchers,
};
use crate::rpc::{self, Reply};
use crate::util::{self, before, first, has_duplicates, is_package, link, pairs, url};
use crate::view::{self, AdapterQuery, Chrome, LogQuery, Nav, Notice};

pub const MAX_BODY: usize = 16 * 1024;
/// The daemon's own limit on one `hub.set` / `hub.phoneset`.
pub const MAX_CHANGES: usize = 60;
/// The longest op id the daemon knows: a phone app's package name (`APP_RE` in ops_device.py: 61 + 8 x 61
/// characters). Every other op id (`telegram.send`, `flow:NAME`) is shorter.
pub const MAX_OP_ID: usize = 549;
/// The most bytes of one reply of the tools service (the largest real one, an activity page of 60 rows, is
/// a few hundred KB): see the README's memory numbers. Lists are capped too (model::MAX_LIST).
pub const MAX_REPLY: usize = 1024 * 1024;
/// All the asks of one request share this time, below the connection's 60 s (server.rs).
const REQUEST_BUDGET: Duration = Duration::from_secs(45);
const CSS: &str = include_str!("../assets/ampi.css");
const FORM: &str = "application/x-www-form-urlencoded";

pub struct App {
    guard: Guard,
    csrf: Csrf,
    cookie: SessionCookie,
    socket: PathBuf,
    limits: Limits,
    clock: fn() -> f64,
    budget: Duration,
}

fn system_clock() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

impl App {
    /// `url` is `https://HOST` (`AMPI_DASH_URL`), `socket` the tools daemon's.
    pub fn new(url: &str, socket: PathBuf) -> Result<App, String> {
        let guard = Guard::ampi(url).map_err(|e| format!("AMPI_DASH_URL: {e}"))?;
        let csrf = Csrf::new().map_err(|e| format!("no randomness for the CSRF key: {e}"))?;
        let limits = Limits {
            max_request: MAX_BODY,
            max_reply: MAX_REPLY,
            connect_timeout: Duration::from_secs(10),
            request_timeout: Duration::from_secs(20),
            reply_timeout: Duration::from_secs(20),
            write_timeout: Duration::from_secs(20),
        };
        Ok(App {
            guard,
            csrf,
            cookie: SessionCookie::ampi(),
            socket,
            limits,
            clock: system_clock,
            budget: REQUEST_BUDGET,
        })
    }

    /// For tests: a fixed clock and shorter deadlines.
    pub fn with_clock(mut self, clock: fn() -> f64) -> App {
        self.clock = clock;
        self
    }

    pub fn with_timeouts(mut self, reply: Duration) -> App {
        self.limits.reply_timeout = reply;
        self
    }

    /// For tests: the time all the asks of one request share.
    pub fn with_budget(mut self, budget: Duration) -> App {
        self.budget = budget;
        self
    }

    /// When the request that starts now has to be answered.
    fn deadline(&self) -> Instant {
        Instant::now() + self.budget
    }
}

type Shared = Arc<App>;

// ---- responses --------------------------------------------------------------------------------------

fn apply(r: &mut Response, csp: Csp) {
    for (k, v) in security_headers(csp, Cache::NoStore) {
        r.headers_mut().insert(k, v);
    }
}

fn html(status: StatusCode, body: String, forms: bool) -> Response {
    let mut r = Response::new(Body::from(body));
    *r.status_mut() = status;
    r.headers_mut().insert(
        CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    apply(&mut r, if forms { Csp::FORMS } else { Csp::READ });
    r
}

fn see_other(location: &str, cookie: Option<HeaderValue>) -> Response {
    let mut r = Response::new(Body::empty());
    *r.status_mut() = StatusCode::SEE_OTHER;
    // Every location is built from `/ampi/` plus percent-encoded text, so it is always a valid value.
    if let Ok(v) = HeaderValue::from_str(location) {
        r.headers_mut().insert(LOCATION, v);
    }
    if let Some(c) = cookie {
        r.headers_mut().append(SET_COOKIE, c);
    }
    apply(&mut r, Csp::READ);
    r
}

fn bare() -> Chrome {
    Chrome {
        csrf: String::new(),
        nav: Nav::None,
        notice: None,
        now: 0.0,
    }
}

fn signed_out_response(app: &App, clear: bool) -> Response {
    let mut r = html(StatusCode::UNAUTHORIZED, view::signed_out(), false);
    if clear {
        r.headers_mut().append(SET_COOKIE, app.cookie.clear());
    }
    r
}

fn plain(status: StatusCode, heading: &str, text: &str) -> Response {
    html(
        status,
        view::message(&bare(), heading, heading, text),
        false,
    )
}

// ---- the daemon ---------------------------------------------------------------------------------------

#[derive(Debug)]
enum Fail {
    /// Nothing was delivered.
    Down,
    /// No reply in time, or the connection broke after the request went out.
    Unsure,
    SignedOut,
    Refused(String),
    Odd,
}

/// One ask of the tools service, within the request's `deadline` (the budget all its asks share). A
/// request whose time is up gets `Unsure`, as a daemon that did not answer in time.
async fn ask<T: DeserializeOwned>(app: &App, deadline: Instant, request: Value) -> Result<T, Fail> {
    // Only the command is logged, never the daemon's data.
    let cmd = request.get("cmd").and_then(Value::as_str).unwrap_or("?");
    if Instant::now() >= deadline {
        log::warn!("tools service: {cmd}: the request's time is used up");
        return Err(Fail::Unsure);
    }
    let reply = rpc::ask::<T>(&app.socket, &request, &app.limits, deadline)
        .await
        .map_err(|e| {
            log::warn!("tools service: {cmd}: {e}");
            match e {
                AskError::Connect(_) if Instant::now() >= deadline => Fail::Unsure,
                AskError::Connect(_) => Fail::Down,
                AskError::Timeout | AskError::Empty | AskError::Io(_) => Fail::Unsure,
                AskError::TooLarge | AskError::BadJson => Fail::Odd,
            }
        })?;
    match reply {
        Reply::Done(t) => Ok(t),
        Reply::Refused(text) => {
            let error = text.as_deref().unwrap_or("refused");
            if error.starts_with("signed out") || error.starts_with("this link") {
                return Err(Fail::SignedOut);
            }
            Err(Fail::Refused(error.chars().take(400).collect()))
        }
    }
}

fn request(cmd: &str, session: &str, rest: &[(&str, Value)]) -> Value {
    let mut m = Map::new();
    m.insert("cmd".to_string(), json!(cmd));
    m.insert("session".to_string(), json!(session));
    for (k, v) in rest {
        m.insert((*k).to_string(), v.clone());
    }
    Value::Object(m)
}

pub struct Who {
    session: String,
    token: String,
}

fn fail_response(app: &App, who: &Who, nav: Nav, f: Fail, write: bool) -> Response {
    let c = Chrome {
        csrf: who.token.clone(),
        nav,
        notice: None,
        now: (app.clock)(),
    };
    let page = |status, heading: &str, text: &str| {
        html(status, view::message(&c, heading, heading, text), true)
    };
    match f {
        Fail::Down => page(
            StatusCode::SERVICE_UNAVAILABLE,
            "Can't reach Ampi.",
            "Ampi's tools service isn't reachable; try again.",
        ),
        Fail::Unsure if write => page(
            StatusCode::GATEWAY_TIMEOUT,
            "No answer in time.",
            "The tools service didn't answer in time. Your change may or may not have happened: reload the page and look before trying again.",
        ),
        Fail::Unsure => page(
            StatusCode::SERVICE_UNAVAILABLE,
            "Can't reach Ampi.",
            "The tools service didn't answer in time; try again.",
        ),
        Fail::Odd => page(
            StatusCode::BAD_GATEWAY,
            "That didn't read right.",
            "The tools service sent something this page can't read.",
        ),
        Fail::SignedOut => signed_out_response(app, true),
        Fail::Refused(text) => page(StatusCode::CONFLICT, "Not done.", &text),
    }
}

// ---- extractors ---------------------------------------------------------------------------------------------

fn who(app: &App, parts_headers: &http::HeaderMap) -> Option<Who> {
    let session = app.cookie.read(parts_headers)?;
    let token = app.csrf.token(&session);
    Some(Who { session, token })
}

/// A page read: signed in (or the signed-out page), with the query already parsed.
pub struct Get {
    who: Who,
    deadline: Instant,
    query: Vec<(String, String)>,
    chrome: Chrome,
}

fn notice_for(done: Option<&str>, req: Option<&str>) -> Option<Notice> {
    let id = req.filter(|r| (1..=15).contains(&r.len()) && r.bytes().all(|b| b.is_ascii_digit()));
    let wait = match id {
        Some(i) => format!("Request #{i} waits for your Approve in Telegram (30 minutes)."),
        None => "A request waits for your Approve in Telegram (30 minutes).".to_string(),
    };
    let good = |t: &str| {
        Some(Notice {
            bad: false,
            text: t.to_string(),
        })
    };
    match done? {
        "saved" => good("Saved."),
        "asked" => good(&wait),
        "both" => good(&format!("Made stricter at once. {wait}")),
        "paused" => good("Paused."),
        "resumed" => good("On again."),
        "stopped" => good("Stopped. Every watcher waits, every change is refused."),
        "forgotten" => good("Forgotten."),
        "removed" => good("Removed."),
        "moved" => good("Moved."),
        "answered" => good("Answered."),
        "lost" => Some(Notice {
            bad: true,
            text: "Saved, but Google Maps didn't find that address: searches can't start there."
                .to_string(),
        }),
        "working" => good("On it. The result comes in Telegram; reload to see it here."),
        "confirming" => good("Confirm it with your fingerprint on your phone."),
        "same" => good("Nothing to change."),
        "stale" => Some(Notice {
            bad: true,
            text: "This page was open too long; here it is again.".to_string(),
        }),
        _ => None,
    }
}

impl FromRequestParts<Shared> for Get {
    type Rejection = Response;

    async fn from_request_parts(parts: &mut Parts, app: &Shared) -> Result<Get, Response> {
        let navigation = matches!(parts.extensions.get::<Access>(), Some(Access::Navigation));
        let who = if navigation {
            None
        } else {
            who(app, &parts.headers)
        };
        let Some(who) = who else {
            return Err(signed_out_response(app, false));
        };
        let query = parts
            .uri
            .query()
            .and_then(|q| pairs(q.as_bytes()))
            .unwrap_or_default();
        let notice = notice_for(first(&query, "done"), first(&query, "req"));
        let chrome = Chrome {
            csrf: who.token.clone(),
            nav: Nav::None,
            notice,
            now: (app.clock)(),
        };
        Ok(Get {
            who,
            deadline: app.deadline(),
            query,
            chrome,
        })
    }
}

impl Get {
    fn q(&self, key: &str) -> &str {
        first(&self.query, key).unwrap_or("")
    }

    /// `cmd` with the session and the default scope `chat` (dash.py), plus what the page adds.
    async fn hub<T: DeserializeOwned>(
        &self,
        app: &App,
        nav: Nav,
        cmd: &str,
        rest: &[(&str, Value)],
    ) -> Result<T, Response> {
        let mut all = vec![("scope", json!("chat"))];
        all.extend(rest.iter().cloned());
        ask(app, self.deadline, request(cmd, &self.who.session, &all))
            .await
            .map_err(|f| fail_response(app, &self.who, nav, f, false))
    }

    fn page(&mut self, nav: Nav) -> &Chrome {
        self.chrome.nav = nav;
        &self.chrome
    }
}

/// A form post that passed the cookie, size, type, pair and duplicate checks. `csrf_ok` says whether the
/// token belongs to this session; a handler answers a bad one with a redirect, before any daemon call.
pub struct Post {
    who: Who,
    deadline: Instant,
    pairs: Vec<(String, String)>,
    csrf_ok: bool,
}

impl FromRequest<Shared> for Post {
    type Rejection = Response;

    async fn from_request(req: Request, app: &Shared) -> Result<Post, Response> {
        let deadline = app.deadline();
        let (parts, body) = req.into_parts();
        let Some(who) = who(app, &parts.headers) else {
            return Err(signed_out_response(app, false));
        };
        let bytes = form_body(&parts, body).await?;
        let Some(mut all) = pairs(&bytes) else {
            return Err(plain(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Odd form.",
                "That form could not be read; reload the page.",
            ));
        };
        if has_duplicates(&all) {
            return Err(plain(
                StatusCode::BAD_REQUEST,
                "Odd form.",
                "That form had a field twice; reload the page.",
            ));
        }
        let token = all
            .iter()
            .position(|(k, _)| k == "csrf")
            .map(|i| all.remove(i).1)
            .unwrap_or_default();
        let csrf_ok = app.csrf.verify(&who.session, &token);
        Ok(Post {
            who,
            deadline,
            pairs: all,
            csrf_ok,
        })
    }
}

async fn form_body(parts: &Parts, body: Body) -> Result<axum::body::Bytes, Response> {
    let ctype = parts
        .headers
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if ctype
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase()
        != FORM
    {
        return Err(plain(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "Wrong kind of form.",
            "Send a plain form.",
        ));
    }
    let too_big = || {
        plain(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Too big.",
            "That form is too big.",
        )
    };
    let declared = parts
        .headers
        .get(http::header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<usize>().ok());
    if declared.is_some_and(|n| n > MAX_BODY) {
        return Err(too_big());
    }
    axum::body::to_bytes(body, MAX_BODY)
        .await
        .map_err(|_| too_big())
}

impl Post {
    fn get(&self, key: &str) -> &str {
        first(&self.pairs, key).unwrap_or("")
    }

    /// Only these keys (and nothing else) may come with the form.
    fn only(&self, keys: &[&str], prefixes: &[&str]) -> Result<(), Response> {
        let ok = self
            .pairs
            .iter()
            .all(|(k, _)| keys.contains(&k.as_str()) || prefixes.iter().any(|p| k.starts_with(p)));
        if ok {
            Ok(())
        } else {
            Err(plain(
                StatusCode::BAD_REQUEST,
                "Odd form.",
                "That form had a field it should not have; reload the page.",
            ))
        }
    }

    fn odd(text: &str) -> Response {
        plain(StatusCode::BAD_REQUEST, "Odd form.", text)
    }

    /// A write: a timeout says the change may have happened.
    async fn call<T: DeserializeOwned>(
        &self,
        app: &App,
        nav: Nav,
        cmd: &str,
        rest: &[(&str, Value)],
    ) -> Result<T, Response> {
        ask(app, self.deadline, request(cmd, &self.who.session, rest))
            .await
            .map_err(|f| fail_response(app, &self.who, nav, f, true))
    }

    /// A read made on the way to a write: nothing has changed yet, so a timeout is the read's.
    async fn read<T: DeserializeOwned>(
        &self,
        app: &App,
        nav: Nav,
        cmd: &str,
        rest: &[(&str, Value)],
    ) -> Result<T, Response> {
        ask(app, self.deadline, request(cmd, &self.who.session, rest))
            .await
            .map_err(|f| fail_response(app, &self.who, nav, f, false))
    }
}

fn stale(path: &str, extra: &[(&str, &str)]) -> Response {
    let mut q: Vec<(&str, &str)> = extra.to_vec();
    q.push(("done", "stale"));
    see_other(&link(path, &q), None)
}

fn digits15(id: i64) -> Option<String> {
    let s = id.to_string();
    (id > 0 && s.len() <= 15).then_some(s)
}

/// Where a write goes next: `?done=asked&req=N` when the daemon filed an approval, else `?done=plain`.
fn after(path: &str, extra: &[(&str, &str)], d: &Done, plain_done: &str) -> Response {
    let mut q: Vec<(&str, &str)> = extra.to_vec();
    let req = d.approval.and_then(digits15);
    match &req {
        Some(id) => {
            q.push(("done", if d.changed() > 0 { "both" } else { "asked" }));
            q.push(("req", id));
        }
        None => q.push(("done", plain_done)),
    }
    see_other(&link(path, &q), None)
}

// ---- guard and headers layers -------------------------------------------------------------------------------

async fn guard_layer(State(app): State<Shared>, req: Request, next: Next) -> Response {
    let (parts, body) = req.into_parts();
    match app.guard.check_parts(&parts) {
        Ok(access) => {
            let mut req = Request::from_parts(parts, body);
            req.extensions_mut().insert(access);
            next.run(req).await
        }
        Err(refusal) => {
            let status =
                StatusCode::from_u16(refusal.suggested_status()).unwrap_or(StatusCode::FORBIDDEN);
            plain(status, "Not here.", "This request was refused.")
        }
    }
}

/// The outermost layer: whatever a handler or axum itself answered (404, 405, 413, 415, 422) carries the
/// security headers (P16).
async fn headers_layer(req: Request, next: Next) -> Response {
    let mut r = next.run(req).await;
    if !r
        .headers()
        .contains_key(http::header::CONTENT_SECURITY_POLICY)
    {
        apply(&mut r, Csp::READ);
    }
    r
}

// ---- pages ----------------------------------------------------------------------------------------------------

async fn pulse(State(app): State<Shared>, mut g: Get) -> Response {
    let h: Home = match g.hub(&app, Nav::Pulse, "hub.home", &[]).await {
        Ok(h) => h,
        Err(r) => return r,
    };
    html(StatusCode::OK, view::pulse(g.page(Nav::Pulse), &h), true)
}

/// One request in full, with its buttons (`?id=N`).
async fn request_page(State(app): State<Shared>, mut g: Get) -> Response {
    let Some(id) = before(g.q("id")) else {
        return not_found().await;
    };
    let r: AskedFor = match g
        .hub(&app, Nav::Pulse, "hub.request", &[("id", json!(id))])
        .await
    {
        Ok(r) => r,
        Err(r) => return r,
    };
    html(StatusCode::OK, view::request(g.page(Nav::Pulse), &r), true)
}

async fn log_page(State(app): State<Shared>, mut g: Get) -> Response {
    let cap = |s: &str| s.chars().take(120).collect::<String>();
    let q = LogQuery {
        name: cap(g.q("name")),
        op: cap(g.q("op")),
        status: cap(g.q("status")),
        before: before(g.q("before")),
    };
    let mut rest: Vec<(&str, Value)> = Vec::new();
    for (k, v) in [("name", &q.name), ("op", &q.op), ("status", &q.status)] {
        if !v.is_empty() {
            rest.push((k, json!(v)));
        }
    }
    if let Some(b) = q.before {
        rest.push(("before", json!(b)));
    }
    let a: Activity = match g.hub(&app, Nav::Pulse, "hub.activity", &rest).await {
        Ok(a) => a,
        Err(r) => return r,
    };
    let w: Watchers = match g.hub(&app, Nav::Pulse, "hub.watchers", &[]).await {
        Ok(w) => w,
        Err(r) => return r,
    };
    html(
        StatusCode::OK,
        view::log(g.page(Nav::Pulse), &a, &w.watchers, &q),
        true,
    )
}

async fn flows(State(app): State<Shared>, mut g: Get) -> Response {
    let w: Watchers = match g.hub(&app, Nav::Flows, "hub.watchers", &[]).await {
        Ok(w) => w,
        Err(r) => return r,
    };
    let t: Topics = match g.hub(&app, Nav::Flows, "hub.topics", &[]).await {
        Ok(t) => t,
        Err(r) => return r,
    };
    let open = g.q("w").to_string();
    html(
        StatusCode::OK,
        view::flows(g.page(Nav::Flows), &w.watchers, &t, &open),
        true,
    )
}

async fn adapters(State(app): State<Shared>, mut g: Get) -> Response {
    let scope = match g.q("scope") {
        "" => "chat".to_string(),
        s => s.chars().take(200).collect(),
    };
    let q = AdapterQuery {
        q: g.q("q").chars().take(120).collect(),
        mine: g.q("mine") == "1",
    };
    let a: Abilities = match g
        .hub(
            &app,
            Nav::Adapters,
            "hub.abilities",
            &[("scope", json!(scope))],
        )
        .await
    {
        Ok(a) => a,
        Err(r) => return r,
    };
    let t: Topics = match g.hub(&app, Nav::Adapters, "hub.topics", &[]).await {
        Ok(t) => t,
        Err(r) => return r,
    };
    let w: Watchers = match g.hub(&app, Nav::Adapters, "hub.watchers", &[]).await {
        Ok(w) => w,
        Err(r) => return r,
    };
    let mut places = vec![("chat".to_string(), "Everywhere".to_string())];
    places.extend(t.topics.iter().map(|x| {
        (
            x.scope.clone(),
            format!(
                "Topic: {}",
                if x.title.is_empty() {
                    &x.place
                } else {
                    &x.title
                }
            ),
        )
    }));
    places.extend(
        w.watchers
            .iter()
            .map(|x| (x.scope.clone(), format!("Watcher: {}", x.name))),
    );
    if !places.iter().any(|(v, _)| *v == a.scope) {
        places.push((a.scope.clone(), a.scope.clone()));
    }
    html(
        StatusCode::OK,
        view::adapters(g.page(Nav::Adapters), &a, &places, &q),
        true,
    )
}

async fn setup(State(app): State<Shared>, mut g: Get) -> Response {
    let o: Overview = match g.hub(&app, Nav::Setup, "hub.overview", &[]).await {
        Ok(o) => o,
        Err(r) => return r,
    };
    html(StatusCode::OK, view::setup(g.page(Nav::Setup), &o), true)
}

async fn topics(State(app): State<Shared>, mut g: Get) -> Response {
    let t: Topics = match g.hub(&app, Nav::Setup, "hub.topics", &[]).await {
        Ok(t) => t,
        Err(r) => return r,
    };
    html(StatusCode::OK, view::topics(g.page(Nav::Setup), &t), true)
}

async fn given(State(app): State<Shared>, mut g: Get) -> Response {
    let v: Given = match g.hub(&app, Nav::Setup, "hub.given", &[]).await {
        Ok(v) => v,
        Err(r) => return r,
    };
    html(StatusCode::OK, view::given(g.page(Nav::Setup), &v), true)
}

async fn phone(State(app): State<Shared>, mut g: Get) -> Response {
    let p: Phone = match g.hub(&app, Nav::Setup, "hub.phone", &[]).await {
        Ok(p) => p,
        Err(r) => return r,
    };
    html(StatusCode::OK, view::phone(g.page(Nav::Setup), &p), true)
}

/// Personal info: `?e=NAME` opens an entry, `?add=KIND` an empty form.
async fn info(State(app): State<Shared>, mut g: Get) -> Response {
    let i: Info = match g.hub(&app, Nav::Setup, "hub.info", &[]).await {
        Ok(i) => i,
        Err(r) => return r,
    };
    let (open, add) = (g.q("e").to_string(), g.q("add").to_string());
    html(
        StatusCode::OK,
        view::info(g.page(Nav::Setup), &i, &open, &add),
        true,
    )
}

async fn stylesheet() -> Response {
    let mut r = Response::new(Body::from(CSS));
    r.headers_mut().insert(
        CONTENT_TYPE,
        HeaderValue::from_static("text/css; charset=utf-8"),
    );
    apply(&mut r, Csp::READ);
    r
}

async fn not_found() -> Response {
    plain(StatusCode::NOT_FOUND, "Nothing here.", "No such page.")
}

fn old(to: &'static str) -> impl Fn() -> std::future::Ready<Response> + Clone {
    move || std::future::ready(see_other(&url(to), None))
}

// ---- sign in and out ---------------------------------------------------------------------------------------------

/// `GET /login?k=KEY`: a form only, never redeems; only a key of the right shape gets the form (P7).
async fn login_form(uri: http::Uri) -> Response {
    let q = uri
        .query()
        .and_then(|q| pairs(q.as_bytes()))
        .unwrap_or_default();
    let keys: Vec<&str> = q
        .iter()
        .filter(|(k, _)| k == "k")
        .map(|(_, v)| v.as_str())
        .collect();
    match keys.as_slice() {
        [k] if util::is_key(k) => html(StatusCode::OK, view::login_form(k), true),
        _ => html(StatusCode::UNAUTHORIZED, view::login_refused(), false),
    }
}

async fn login_post(State(app): State<Shared>, req: Request) -> Response {
    let deadline = app.deadline();
    let (parts, body) = req.into_parts();
    let bytes = match form_body(&parts, body).await {
        Ok(b) => b,
        Err(r) => return r,
    };
    let Some(all) = pairs(&bytes) else {
        return plain(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Odd form.",
            "That form could not be read.",
        );
    };
    let key = match all.as_slice() {
        [(k, v)] if k == "k" && util::is_key(v) => v.clone(),
        _ => return html(StatusCode::UNAUTHORIZED, view::login_refused(), false),
    };
    let reply: Result<Login, Fail> =
        ask(&app, deadline, json!({"cmd": "web.login", "key": key})).await;
    match reply {
        Ok(l) => match app.cookie.set(&l.session, 43_200) {
            Some(cookie) => see_other(&url("/"), Some(cookie)),
            None => html(
                StatusCode::BAD_GATEWAY,
                view::message(
                    &bare(),
                    "That didn't read right.",
                    "That didn't read right.",
                    "The tools service sent a session this page can't use.",
                ),
                false,
            ),
        },
        // Whatever the daemon refuses with, a failed sign-in never touches an existing cookie (P7).
        Err(Fail::SignedOut | Fail::Refused(_)) => {
            html(StatusCode::UNAUTHORIZED, view::login_refused(), false)
        }
        Err(Fail::Down) => plain(
            StatusCode::SERVICE_UNAVAILABLE,
            "Can't reach Ampi.",
            "Ampi's tools service isn't reachable; try again.",
        ),
        // The key went out and no answer came: the daemon may have used it up.
        Err(Fail::Unsure) => plain(
            StatusCode::SERVICE_UNAVAILABLE,
            "No answer in time.",
            "The sign-in link may have been used already. If it doesn't work again, send /dashboard to Ampi for a new one.",
        ),
        Err(Fail::Odd) => plain(
            StatusCode::BAD_GATEWAY,
            "That didn't read right.",
            "The tools service sent something this page can't read.",
        ),
    }
}

async fn logout(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/", &[]);
    }
    if let Err(r) = p.only(&[], &[]) {
        return r;
    }
    let r: Result<Done, Fail> =
        ask(&app, p.deadline, request("web.logout", &p.who.session, &[])).await;
    match r {
        Ok(_) | Err(Fail::SignedOut) => see_other(&url("/"), Some(app.cookie.clear())),
        Err(f) => fail_response(&app, &p.who, Nav::None, f, true),
    }
}

// ---- writes --------------------------------------------------------------------------------------------------------------

async fn stop(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/", &[]);
    }
    if let Err(r) = p.only(&[], &[]) {
        return r;
    }
    match p.call::<Done>(&app, Nav::Pulse, "hub.stop", &[]).await {
        Ok(_) => see_other(&link("/", &[("done", "stopped")]), None),
        Err(r) => r,
    }
}

/// With a `scope`: turn that watcher on (Flows). Without: turn everything on again (Pulse).
async fn resume(State(app): State<Shared>, p: Post) -> Response {
    let scope = p.get("scope").to_string();
    let (back, nav) = if scope.is_empty() {
        ("/", Nav::Pulse)
    } else {
        ("/flows", Nav::Flows)
    };
    if !p.csrf_ok {
        return stale(back, &[]);
    }
    if let Err(r) = p.only(&["scope"], &[]) {
        return r;
    }
    let rest = if scope.is_empty() {
        [("scopes", json!([])), ("everything", json!(true))]
    } else {
        [("scopes", json!([scope])), ("everything", json!(false))]
    };
    match p.call::<Done>(&app, nav, "hub.resume", &rest).await {
        Ok(d) => after(back, &[], &d, "resumed"),
        Err(r) => r,
    }
}

/// One of a request's buttons. The daemon checks that the request has it and still waits.
async fn decide(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/", &[]);
    }
    if let Err(r) = p.only(&["id", "choice", "sure"], &[]) {
        return r;
    }
    let Some(id) = before(p.get("id")) else {
        return Post::odd("That request could not be read; reload the page.");
    };
    let rest = [
        ("id", json!(id)),
        ("choice", json!(p.get("choice"))),
        ("confirmed", json!(p.get("sure") == "1")),
    ];
    match p
        .call::<Decided>(&app, Nav::Pulse, "hub.decide", &rest)
        .await
    {
        Ok(d) => {
            let done = match d.status.as_str() {
                "working" => "working",
                "confirming" => "confirming",
                _ => "answered",
            };
            see_other(
                &link("/request", &[("id", &id.to_string()), ("done", done)]),
                None,
            )
        }
        Err(r) => r,
    }
}

async fn pause(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/flows", &[]);
    }
    if let Err(r) = p.only(&["scope"], &[]) {
        return r;
    }
    match p
        .call::<Done>(
            &app,
            Nav::Flows,
            "hub.pause",
            &[("scopes", json!([p.get("scope")]))],
        )
        .await
    {
        Ok(_) => see_other(&link("/flows", &[("done", "paused")]), None),
        Err(r) => r,
    }
}

async fn deliver(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/flows", &[]);
    }
    if let Err(r) = p.only(&["scope", "topic"], &[]) {
        return r;
    }
    let topic = p.get("topic");
    match p
        .call::<Done>(
            &app,
            Nav::Flows,
            "hub.deliver",
            &[("scope", json!(p.get("scope"))), ("topic", json!(topic))],
        )
        .await
    {
        Ok(d) => after("/flows", &[], &d, "moved"),
        Err(r) => r,
    }
}

async fn role(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/topics", &[]);
    }
    if let Err(r) = p.only(&["scope", "role"], &[]) {
        return r;
    }
    let text = p.get("role").replace("\r\n", "\n");
    match p
        .call::<Done>(
            &app,
            Nav::Setup,
            "hub.role",
            &[("scope", json!(p.get("scope"))), ("role", json!(text))],
        )
        .await
    {
        Ok(d) => after("/topics", &[], &d, "saved"),
        Err(r) => r,
    }
}

/// One entry's whole form: the daemon checks every field (`f.NAME`) and whether the entry changed since.
async fn infosave(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/info", &[]);
    }
    if let Err(r) = p.only(
        &[
            "entry",
            "kind",
            "rev",
            "name",
            "search",
            "revealable",
            "default",
        ],
        &["f."],
    ) {
        return r;
    }
    let fields: Map<String, Value> = p
        .pairs
        .iter()
        .filter_map(|(k, v)| Some((k.strip_prefix("f.")?.to_string(), json!(v))))
        .collect();
    let on = |k: &str| json!(p.get(k) == "1");
    let rest = [
        ("entry", json!(p.get("entry"))),
        ("kind", json!(p.get("kind"))),
        ("rev", json!(p.get("rev"))),
        ("name", json!(p.get("name").trim())),
        ("fields", Value::Object(fields)),
        ("search", on("search")),
        ("revealable", on("revealable")),
        ("default", on("default")),
    ];
    match p
        .call::<InfoSaved>(&app, Nav::Setup, "hub.infosave", &rest)
        .await
    {
        Ok(s) => {
            let done = match (s.changed, s.lost) {
                (0, _) => "same",
                (_, true) => "lost",
                _ => "saved",
            };
            see_other(&link("/info", &[("e", &s.entry), ("done", done)]), None)
        }
        Err(r) => r,
    }
}

async fn infodelete(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/info", &[]);
    }
    if let Err(r) = p.only(&["entry", "rev"], &[]) {
        return r;
    }
    let rest = [
        ("entry", json!(p.get("entry"))),
        ("rev", json!(p.get("rev"))),
    ];
    match p
        .call::<Done>(&app, Nav::Setup, "hub.infodelete", &rest)
        .await
    {
        Ok(_) => see_other(&link("/info", &[("done", "removed")]), None),
        Err(r) => r,
    }
}

async fn forget(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/topics", &[]);
    }
    if let Err(r) = p.only(&["scope"], &[]) {
        return r;
    }
    match p
        .call::<Done>(
            &app,
            Nav::Setup,
            "hub.forget",
            &[("scope", json!(p.get("scope")))],
        )
        .await
    {
        Ok(_) => see_other(&link("/topics", &[("done", "forgotten")]), None),
        Err(r) => r,
    }
}

/// `key` is `serde_json::to_string(key)` from the page: an array of one or two strings or integers (P5).
fn revoke_key(text: &str) -> Option<Vec<Scalar>> {
    let key: Vec<Scalar> = serde_json::from_str(text).ok()?;
    (matches!(key.len(), 1 | 2)
        && key
            .iter()
            .all(|k| matches!(k, Scalar::Str(_) | Scalar::Int(_))))
    .then_some(key)
}

async fn revoke(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/given", &[]);
    }
    if let Err(r) = p.only(&["kind", "key"], &[]) {
        return r;
    }
    let kind = p.get("kind");
    let Some(key) =
        revoke_key(p.get("key")).filter(|_| matches!(kind, "telegram" | "site" | "watcher"))
    else {
        return plain(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Odd form.",
            "That permission could not be read; reload the page.",
        );
    };
    match p
        .call::<Done>(
            &app,
            Nav::Setup,
            "hub.revoke",
            &[("kind", json!(kind)), ("key", json!(key))],
        )
        .await
    {
        Ok(_) => see_other(&link("/given", &[("done", "removed")]), None),
        Err(r) => r,
    }
}

/// The rows of a switch form: `old.<id>` and `m.<id>`, sent as `{id: [old, new]}` only where they differ.
fn changes_of(p: &Post, allowed: &[&str]) -> Result<Map<String, Value>, Response> {
    let mut news: Vec<(&str, &str)> = Vec::new();
    for (k, v) in &p.pairs {
        if let Some(id) = k.strip_prefix("m.") {
            news.push((id, v));
        }
    }
    let mut out = Map::new();
    for (id, new) in news {
        let old = first(&p.pairs, &format!("old.{id}"));
        let (Some(old), true) = (old, !id.is_empty() && id.len() <= MAX_OP_ID) else {
            return Err(Post::odd(
                "That form had a row it could not place; reload the page.",
            ));
        };
        if !allowed.contains(&old) || !allowed.contains(&new) {
            return Err(Post::odd(
                "That form had a mode it should not have; reload the page.",
            ));
        }
        if old != new {
            out.insert(id.to_string(), json!([old, new]));
        }
    }
    Ok(out)
}

async fn set(State(app): State<Shared>, p: Post) -> Response {
    let scope = p.get("scope").to_string();
    fn scoped<'a>(scope: &'a str, extra: &[(&'a str, &'a str)]) -> Vec<(&'a str, &'a str)> {
        let mut q = vec![("scope", scope)];
        q.extend_from_slice(extra);
        q
    }
    let back = |extra: &[(&'static str, &'static str)]| scoped(scope.as_str(), extra);
    if !p.csrf_ok {
        return stale("/adapters", &back(&[]));
    }
    if let Err(r) = p.only(&["scope", "adapter"], &["old.", "m."]) {
        return r;
    }
    let changes = match changes_of(&p, &MODES) {
        Ok(c) => c,
        Err(r) => return r,
    };
    if changes.len() > MAX_CHANGES {
        return Post::odd("At most 60 changes at once. Save fewer, then the rest.");
    }
    if changes.is_empty() {
        return see_other(&link("/adapters", &back(&[("done", "same")])), None);
    }
    match p
        .call::<Done>(
            &app,
            Nav::Adapters,
            "hub.set",
            &[("scope", json!(scope)), ("changes", Value::Object(changes))],
        )
        .await
    {
        Ok(d) => after("/adapters", &back(&[]), &d, "saved"),
        Err(r) => r,
    }
}

async fn phoneset(State(app): State<Shared>, p: Post) -> Response {
    if !p.csrf_ok {
        return stale("/phone", &[]);
    }
    let adding = p.pairs.iter().any(|(k, _)| k == "app");
    let changes = if adding {
        if let Err(r) = p.only(&["app", "mode"], &[]) {
            return r;
        }
        let (app_name, mode) = (p.get("app").trim().to_string(), p.get("mode").to_string());
        if !is_package(&app_name) || !PHONE_MODES.contains(&mode.as_str()) {
            return plain(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Not a package.",
                "A package name, like com.wolt.android.",
            );
        }
        // The page does not know the app's mode now: ask first (a read, so it may be asked again).
        let now: Phone = match p
            .read(&app, Nav::Setup, "hub.phone", &[("scope", json!("chat"))])
            .await
        {
            Ok(n) => n,
            Err(r) => return r,
        };
        let current = now
            .apps
            .iter()
            .find(|a| a.app == app_name)
            .map_or(now.default.clone(), |a| a.mode.clone());
        let mut m = Map::new();
        if current != mode {
            m.insert(app_name, json!([current, mode]));
        }
        m
    } else {
        if let Err(r) = p.only(&[], &["old.", "m."]) {
            return r;
        }
        match changes_of(&p, &PHONE_MODES) {
            Ok(c) => c,
            Err(r) => return r,
        }
    };
    if changes.len() > MAX_CHANGES {
        return Post::odd("At most 60 changes at once. Save fewer, then the rest.");
    }
    if changes.is_empty() {
        return see_other(&link("/phone", &[("done", "same")]), None);
    }
    match p
        .call::<Done>(
            &app,
            Nav::Setup,
            "hub.phoneset",
            &[("changes", Value::Object(changes))],
        )
        .await
    {
        Ok(d) => after("/phone", &[], &d, "saved"),
        Err(r) => r,
    }
}

// ---- the router --------------------------------------------------------------------------------------------------------------

pub fn router(app: Shared) -> Router {
    Router::new()
        .route("/", get(pulse))
        .route("/request", get(request_page))
        .route("/decide", post(decide))
        .route("/log", get(log_page))
        .route("/flows", get(flows))
        .route("/adapters", get(adapters))
        .route("/setup", get(setup))
        .route("/topics", get(topics))
        .route("/info", get(info))
        .route("/infosave", post(infosave))
        .route("/infodelete", post(infodelete))
        .route("/given", get(given))
        .route("/phone", get(phone))
        .route("/login", get(login_form).post(login_post))
        .route("/logout", post(logout))
        .route("/stop", post(stop))
        .route("/resume", post(resume))
        .route("/pause", post(pause))
        .route("/deliver", post(deliver))
        .route("/role", post(role))
        .route("/forget", post(forget))
        .route("/revoke", post(revoke))
        .route("/set", post(set))
        .route("/phoneset", post(phoneset))
        .route("/ampi.css", get(stylesheet))
        // dash.py's page URLs, for bookmarks
        .route("/abilities", get(old("/adapters")))
        .route("/watchers", get(old("/flows")))
        .route("/activity", get(old("/log")))
        .route("/home", get(old("/")))
        .fallback(not_found)
        .layer(from_fn_with_state(app.clone(), guard_layer))
        .layer(from_fn(headers_layer))
        .with_state(app)
}

/// Every path the router answers, with the method: for the link-walk test.
pub const GET_ROUTES: &[&str] = &[
    "/",
    "/request",
    "/log",
    "/flows",
    "/adapters",
    "/setup",
    "/topics",
    "/info",
    "/given",
    "/phone",
    "/login",
    "/ampi.css",
    "/abilities",
    "/watchers",
    "/activity",
    "/home",
];
pub const POST_ROUTES: &[&str] = &[
    "/login",
    "/logout",
    "/stop",
    "/resume",
    "/decide",
    "/pause",
    "/deliver",
    "/role",
    "/forget",
    "/infosave",
    "/infodelete",
    "/revoke",
    "/set",
    "/phoneset",
];
