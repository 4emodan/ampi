//! The pages, rendered by Leptos on the server (`ssr` only). Everything is plain data in, `String` out;
//! text and attribute values are escaped by the renderer, and nothing here writes raw HTML, inline styles
//! or scripts. Every href, form action and `Location` is built with
//! [`util::link`] / [`util::url`], so it starts with `/ampi/` and carries percent-encoded values.

use leptos::prelude::*;
use leptos::tachys::view::RenderHtml;

use crate::model::{
    Abilities, Action, Activity, AskedFor, Given, Home, Info, InfoEntry, MODES, Overview,
    PHONE_MODES, Phone, Topics, Watcher, mode_word,
};
use crate::util::{link, profile_of, url, when};

/// Which entry of the nav is lit.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Nav {
    Pulse,
    Flows,
    Adapters,
    Setup,
    None,
}

#[derive(Debug, Clone)]
pub struct Notice {
    pub bad: bool,
    pub text: String,
}

/// What every page needs besides its data. An empty `csrf` means "not signed in": no nav, no sign-out.
#[derive(Debug, Clone)]
pub struct Chrome {
    pub csrf: String,
    pub nav: Nav,
    pub notice: Option<Notice>,
    pub now: f64,
}

pub type Tour = &'static [(&'static str, &'static str)];

fn render(v: impl RenderHtml) -> String {
    let owner = Owner::new();
    let html = owner.with(|| v.to_html());
    format!("<!doctype html>{html}")
}

// ---- building blocks ------------------------------------------------------------------------------

fn hidden(name: &str, value: &str) -> AnyView {
    view! { <input type="hidden" name=name.to_string() value=value.to_string()/> }.into_any()
}

fn hiddens(fields: &[(&str, String)]) -> AnyView {
    fields
        .iter()
        .map(|(n, v)| hidden(n, v))
        .collect_view()
        .into_any()
}

/// A form that posts one fixed thing: the hidden fields, a CSRF token and one button.
fn button_form(
    c: &Chrome,
    action: &str,
    fields: &[(&str, String)],
    text: &str,
    class: &str,
) -> AnyView {
    view! {
        <form method="post" action=url(action)>
            <input type="hidden" name="csrf" value=c.csrf.clone()/>
            {hiddens(fields)}
            <button class=format!("btn {class}") type="submit">{text.to_string()}</button>
        </form>
    }
    .into_any()
}

/// The two-press confirm of the old pages: a `<details>` whose summary is the action and whose body is
/// the confirming form.
fn twice(c: &Chrome, action: &str, fields: &[(&str, String)], ask: &str, sure: &str) -> AnyView {
    view! {
        <details class="twice">
            <summary class="btn danger">{ask.to_string()}</summary>
            {button_form(c, action, fields, sure, "danger")}
        </details>
    }
    .into_any()
}

fn dot(status: &str) -> &'static str {
    match status {
        "active" | "done" => "dot ok",
        "failing" | "failed" | "unknown" => "dot bad",
        "paused" | "requested" | "rejected" | "expired" => "dot warn",
        _ => "dot",
    }
}

fn row(title: String, note: String, right: AnyView) -> AnyView {
    view! {
        <div class="row">
            <div class="k">{title}<small>{note}</small></div>
            {right}
        </div>
    }
    .into_any()
}

fn nothing(text: &str) -> AnyView {
    view! { <p class="empty">{text.to_string()}</p> }.into_any()
}

fn tag(text: String, off: bool) -> AnyView {
    view! { <span class=if off { "tag off" } else { "tag" }>{text}</span> }.into_any()
}

fn select(name: &str, label: &str, options: &[(String, String)], current: &str) -> AnyView {
    view! {
        <select name=name.to_string() aria-label=label.to_string()>
            {options
                .iter()
                .map(|(v, t)| {
                    view! { <option value=v.clone() selected=v == current>{t.clone()}</option> }
                })
                .collect_view()}
        </select>
    }
    .into_any()
}

fn nav_link(c: &Chrome, me: Nav, path: &str, text: &str) -> AnyView {
    let on = c.nav == me;
    view! {
        <a class=if on { "nl on" } else { "nl" } href=url(path) aria-current=if on { "page" } else { "false" }>
            {text.to_string()}
        </a>
    }
    .into_any()
}

/// The whole document around one page's body.
fn document(
    c: &Chrome,
    title: &str,
    heading: &str,
    sub: String,
    tour: Tour,
    body: AnyView,
) -> String {
    let signed_in = !c.csrf.is_empty();
    let nav_links = if signed_in {
        view! {
            {nav_link(c, Nav::Pulse, "/", "Pulse")}
            {nav_link(c, Nav::Flows, "/flows", "Flows")}
            {nav_link(c, Nav::Adapters, "/adapters", "Adapters")}
            {nav_link(c, Nav::Setup, "/setup", "Setup")}
        }
        .into_any()
    } else {
        ().into_any()
    };
    let foot = if signed_in {
        view! {
            <div class="foot">
                <b>"Owner"</b>
                <form method="post" action=url("/logout")>
                    <input type="hidden" name="csrf" value=c.csrf.clone()/>
                    <button class="btn" type="submit">"Sign out"</button>
                </form>
            </div>
        }
        .into_any()
    } else {
        ().into_any()
    };
    let notice = match &c.notice {
        Some(n) => view! {
            <p class=if n.bad { "notice bad" } else { "notice" } role="status">{n.text.clone()}</p>
        }
        .into_any(),
        None => ().into_any(),
    };
    let help = if tour.is_empty() {
        ().into_any()
    } else {
        view! {
            <button class="ib" type="button" popovertarget="tour" aria-label="Help and tour">"?"</button>
        }
        .into_any()
    };
    let steps = tour
        .iter()
        .map(|(t, x)| view! { <li><b>{t.to_string()}</b>" " {x.to_string()}</li> })
        .collect_view();
    let page = view! {
        <html lang="en">
            <head>
                <meta charset="utf-8"/>
                <meta name="viewport" content="width=device-width, initial-scale=1"/>
                <meta name="color-scheme" content="light dark"/>
                <title>{format!("{title} · Ampi")}</title>
                <link rel="stylesheet" href=url("/ampi.css")/>
            </head>
            <body>
                <div class="shell">
                    <nav class="nav" aria-label="Main">
                        <a class="brand" href=url("/")>
                            <span class="mark"><i></i><i></i></span>
                            <span class="brandtxt">"ampi"</span>
                        </a>
                        {nav_links}
                        {foot}
                    </nav>
                    <main>
                        <header class="top">
                            <div class="head">
                                <h1>{heading.to_string()}</h1>
                                <p class="sub">{sub}</p>
                            </div>
                            <div class="tools">{help}</div>
                        </header>
                        {notice}
                        {body}
                    </main>
                </div>
                <div id="tour" class="tour" popover="auto">
                    <h2>"Tour"</h2>
                    <ol>{steps}</ol>
                    <button class="btn primary" type="button" popovertarget="tour" popovertargetaction="hide">
                        "Got it"
                    </button>
                </div>
            </body>
        </html>
    };
    render(page)
}

fn section(title: &str, count: Option<String>, body: AnyView) -> AnyView {
    view! {
        <section class="card">
            <div class="cardhead">
                <h2>{title.to_string()}</h2>
                <span class="sub">{count.unwrap_or_default()}</span>
            </div>
            {body}
        </section>
    }
    .into_any()
}

fn setup_tabs(on: &str) -> AnyView {
    let tabs = [
        ("setup", "/setup", "Overview"),
        ("topics", "/topics", "Topics"),
        ("info", "/info", "Info"),
        ("given", "/given", "Given"),
        ("phone", "/phone", "Phone"),
    ];
    view! {
        <div class="tabs">
            {tabs
                .iter()
                .map(|(id, path, text)| {
                    view! {
                        <a class=if *id == on { "chip on" } else { "chip" } href=url(path)>{text.to_string()}</a>
                    }
                })
                .collect_view()}
        </div>
    }
    .into_any()
}

fn action_row(a: &Action, now: f64) -> AnyView {
    let more = if a.items > 1 {
        format!(" ×{}", a.items)
    } else {
        String::new()
    };
    let title = format!(
        "{}{}",
        if a.label.is_empty() { &a.op } else { &a.label },
        more
    );
    let mut text = if a.detail.is_empty() {
        a.args_summary.clone()
    } else {
        a.detail.join("\n")
    };
    if !a.result.is_empty() && a.status != "done" {
        text.push_str(&format!("\n→ {}", a.result));
    }
    view! {
        <details class="kv">
            <summary>
                <span class=dot(&a.status)></span>
                {title}
                <span class="note">{format!("{} · {} · {}", a.name, when(a.at, now), a.status)}</span>
            </summary>
            <pre>{text}</pre>
        </details>
    }
    .into_any()
}

// ---- errors and signed out ----------------------------------------------------------------------

/// A plain page with a sentence (and the nav, when signed in): 404, 409, 503 and friends.
pub fn message(c: &Chrome, title: &str, heading: &str, text: &str) -> String {
    let body = view! {
        <section class="card">
            <p>{text.to_string()}</p>
            <p><a class="btn" href=url("/")>"Back to Pulse"</a></p>
        </section>
    };
    document(c, title, heading, String::new(), &[], body.into_any())
}

pub fn signed_out() -> String {
    let c = Chrome {
        csrf: String::new(),
        nav: Nav::None,
        notice: None,
        now: 0.0,
    };
    let body = view! {
        <section class="card">
            <p>"Send /dashboard to Ampi and she hands you a new link."</p>
        </section>
    };
    document(
        &c,
        "Signed out",
        "Signed out.",
        "Doors are for the owner only.".to_string(),
        &[],
        body.into_any(),
    )
}

/// `GET /login?k=KEY`: one form, never redeems the key (a link preview cannot burn it).
pub fn login_form(key: &str) -> String {
    let c = Chrome {
        csrf: String::new(),
        nav: Nav::None,
        notice: None,
        now: 0.0,
    };
    let body = view! {
        <section class="card">
            <form method="post" action=url("/login") class="stack">
                <input type="hidden" name="k" value=key.to_string()/>
                <button class="btn primary" type="submit">"Sign in"</button>
            </form>
        </section>
    };
    document(
        &c,
        "Sign in",
        "Ampi would like a word.",
        "One tap, and she lets you in.".to_string(),
        &[],
        body.into_any(),
    )
}

pub fn login_refused() -> String {
    let c = Chrome {
        csrf: String::new(),
        nav: Nav::None,
        notice: None,
        now: 0.0,
    };
    let body = view! {
        <section class="card">
            <p>"This link was used or is too old: send /dashboard to Ampi again."</p>
        </section>
    };
    document(
        &c,
        "Sign in",
        "Not that link.",
        "Each one works once.".to_string(),
        &[],
        body.into_any(),
    )
}

// ---- Pulse ------------------------------------------------------------------------------------------

/// Ampi's verdict, from what `hub.home` says.
pub fn verdict(h: &Home) -> String {
    if h.stopped {
        return "On hold. Watchers wait, chat still answers.".to_string();
    }
    let failing = h.watchers.iter().filter(|w| w.status == "failing").count();
    let n = failing + h.pending.len();
    if n == 1 {
        "1 thing wants a word. The rest behave.".to_string()
    } else if n > 1 {
        format!("{n} things want a word. The rest behave.")
    } else if h.changes == "off" {
        "Changes are off. She reads, she doesn't touch.".to_string()
    } else {
        "All quiet. Nobody misbehaves.".to_string()
    }
}

const PULSE_TOUR: Tour = &[
    (
        "Ampi tells you first.",
        "The headline is her verdict on everything below: short when things are fine, specific when not.",
    ),
    (
        "Waiting on you.",
        "Open a request to read all of it and answer it, here or in Telegram. Requests from social mode stay in Telegram.",
    ),
    (
        "Last 24 hours.",
        "What the watchers did in the last day, counted as actions, not runs.",
    ),
    (
        "Hold.",
        "Stop everything pauses every watcher and refuses every change in your chats, until you turn it on again here.",
    ),
    (
        "Log.",
        "The latest actions. The whole list, with filters, is behind the link.",
    ),
];

pub fn pulse(c: &Chrome, h: &Home) -> String {
    let now = c.now;
    let count = |k: &str| h.today.get(k).copied().unwrap_or(0);
    let stats = [
        (count("done"), "done"),
        (
            i64::try_from(h.pending.len()).unwrap_or(0),
            "waiting for you",
        ),
        (count("failed") + count("unknown"), "failed or unclear"),
        (count("rejected") + count("expired"), "not allowed"),
    ];
    let waiting = if h.pending.is_empty() {
        nothing("Inbox zero. Suspicious, but fine.")
    } else {
        h.pending
            .iter()
            .map(|p| {
                let first: String = p
                    .summary
                    .lines()
                    .take(3)
                    .collect::<Vec<_>>()
                    .join(" ")
                    .chars()
                    .take(200)
                    .collect();
                let until = p
                    .expires
                    .map(|e| format!(", until {}", when(Some(e), now)))
                    .unwrap_or_default();
                row(
                    format!("#{} · {}", p.id, first),
                    format!("asked {}{}", when(p.at, now), until),
                    view! { <a class="btn" href=link("/request", &[("id", &p.id.to_string())])>"Review"</a> }
                        .into_any(),
                )
            })
            .collect_view()
            .into_any()
    };
    let today = view! {
        <div class="stats">
            {stats
                .iter()
                .map(|(n, what)| view! { <div><b>{n.to_string()}</b><span>{what.to_string()}</span></div> })
                .collect_view()}
        </div>
        {if h.watchers.is_empty() {
            nothing("No watchers yet.")
        } else {
            h.watchers
                .iter()
                .map(|w| {
                    view! {
                        <a class="line" href=link("/flows", &[("w", &w.scope)])>
                            <span class=dot(&w.status)></span>
                            <span class="grow">{w.name.clone()}</span>
                            <span class="note">{format!("{} · {}", w.status, when(w.last, now))}</span>
                        </a>
                    }
                })
                .collect_view()
                .into_any()
        }}
    };
    let log = view! {
        {if h.recent.is_empty() { nothing("Nothing yet.") } else { h.recent.iter().map(|a| action_row(a, now)).collect_view().into_any() }}
        <p><a class="btn" href=url("/log")>"The whole log"</a></p>
    };
    let hold = if h.stopped {
        view! {
            <p>"Everything is stopped: watchers were paused and changes are refused in every chat. Reading, the web browser and workspace files still work."</p>
            <form method="post" action=url("/resume")>
                <input type="hidden" name="csrf" value=c.csrf.clone()/>
                <button class="btn primary" type="submit">"Turn on again"</button>
            </form>
        }
        .into_any()
    } else {
        view! {
            <p>"Pauses every watcher and refuses every change in your chats."</p>
            {twice(c, "/stop", &[], "Stop everything", "Yes, stop all of it")}
        }
        .into_any()
    };
    let body = view! {
        <div class="grid">
            <div class="wide">
                {section("Waiting on you", Some(h.pending.len().to_string()), waiting)}
            </div>
            <div class="narrow">{section("Last 24 hours", None, today.into_any())}</div>
            <div class="wide">{section("Log", Some("latest".to_string()), log.into_any())}</div>
            <div class="narrow">{section("Hold", None, hold)}</div>
        </div>
    };
    let sub = format!(
        "{} watcher(s) · {} waiting for you · changes {}",
        h.watchers.len(),
        h.pending.len(),
        if h.changes.is_empty() {
            "usual"
        } else {
            mode_word(&h.changes)
        }
    );
    document(c, "Pulse", &verdict(h), sub, PULSE_TOUR, body.into_any())
}

// ---- One request ----------------------------------------------------------------------------------------

const REQUEST_TOUR: Tour = &[
    (
        "Read first.",
        "Everything Ampi asks for, in full. Text she quotes may be written by others.",
    ),
    (
        "Answer.",
        "The same buttons as in Telegram. High risk asks twice.",
    ),
    (
        "Once.",
        "A request is answered once, here or there. The outcome is reported in Telegram too.",
    ),
];

pub fn request(c: &Chrome, r: &AskedFor) -> String {
    let id = r.id.to_string();
    let buttons = r
        .buttons
        .iter()
        .map(|b| {
            let mut fields = vec![("id", id.clone()), ("choice", b.key.clone())];
            if b.confirm {
                fields.push(("sure", "1".to_string()));
                return twice(
                    c,
                    "/decide",
                    &fields,
                    &b.label,
                    &format!("High risk. Yes: {}", b.label),
                );
            }
            let class = if b.key == "reject" { "danger" } else { "" };
            button_form(c, "/decide", &fields, &b.label, class)
        })
        .collect_view();
    let reason = if r.reason.is_empty() {
        ().into_any()
    } else {
        section(
            "Why",
            None,
            view! { <pre>{r.reason.clone()}</pre> }.into_any(),
        )
    };
    let outcome = if r.result.is_empty() {
        ().into_any()
    } else {
        section(
            "Result",
            None,
            view! { <pre>{r.result.clone()}</pre> }.into_any(),
        )
    };
    let body = view! {
        {outcome}
        {section("The request", None, view! { <pre>{r.summary.clone()}</pre> }.into_any())}
        {reason}
        <div class="actions">{buttons}<a class="btn" href=url("/")>"Back"</a></div>
    };
    let state = match r.status.as_str() {
        "pending" if r.buttons.is_empty() => "waiting for your fingerprint",
        "pending" => "waiting for you",
        "approved" => "being carried out",
        s => s,
    };
    let until = match r.expires {
        Some(e) if r.status == "pending" => format!(", until {}", when(Some(e), c.now)),
        _ => String::new(),
    };
    document(
        c,
        "Request",
        &format!("Request #{id}"),
        format!("{state} · asked {}{until}", when(r.at, c.now)),
        REQUEST_TOUR,
        body.into_any(),
    )
}

// ---- Log ----------------------------------------------------------------------------------------------

const LOG_TOUR: Tour = &[
    (
        "Filters.",
        "Watcher, action and result narrow the list. Show applies them.",
    ),
    ("Older.", "Sixty actions per page; Older goes further back."),
    (
        "Refresh.",
        "The page does not update by itself: reload it, or press Refresh.",
    ),
];

pub struct LogQuery {
    pub name: String,
    pub op: String,
    pub status: String,
    pub before: Option<i64>,
}

pub fn log(c: &Chrome, a: &Activity, watchers: &[Watcher], q: &LogQuery) -> String {
    let now = c.now;
    let mut names: Vec<(String, String)> = vec![(String::new(), "All watchers".to_string())];
    names.extend(watchers.iter().map(|w| (w.name.clone(), w.name.clone())));
    let mut ops: Vec<(String, String)> = vec![(String::new(), "All actions".to_string())];
    if !q.op.is_empty() {
        ops.push((q.op.clone(), q.op.clone()));
    }
    for r in &a.actions {
        if !ops.iter().any(|(v, _)| *v == r.op) {
            ops.push((
                r.op.clone(),
                if r.label.is_empty() {
                    r.op.clone()
                } else {
                    r.label.clone()
                },
            ));
        }
    }
    let statuses: Vec<(String, String)> = [
        ("", "Any result"),
        ("done", "Done"),
        ("requested", "Asked"),
        ("rejected", "Rejected"),
        ("expired", "Not answered"),
        ("failed", "Failed"),
        ("unknown", "Unclear"),
    ]
    .iter()
    .map(|(v, t)| (v.to_string(), t.to_string()))
    .collect();
    let last = a
        .actions
        .last()
        .map(|r| r.id.to_string())
        .unwrap_or_default();
    let older = if a.actions.len() >= 60 {
        view! { <a class="btn" href=link("/log", &[("name", &q.name), ("op", &q.op), ("status", &q.status), ("before", &last)])>"Older"</a> }
            .into_any()
    } else {
        ().into_any()
    };
    let refresh = link(
        "/log",
        &[("name", &q.name), ("op", &q.op), ("status", &q.status)],
    );
    let asked = if a.chat.is_empty() {
        nothing("Nothing yet.")
    } else {
        a.chat
            .iter()
            .map(|r| {
                view! {
                    <details class="kv">
                        <summary>
                            {format!("#{} · {}", r.id, r.status)}
                            <span class="note">{when(r.at, now)}</span>
                        </summary>
                        <pre>{r.summary.clone()}</pre>
                        <p><a class="btn" href=link("/request", &[("id", &r.id.to_string())])>"Open"</a></p>
                    </details>
                }
            })
            .collect_view()
            .into_any()
    };
    let changes = if a.changes.is_empty() {
        nothing("Nothing yet.")
    } else {
        a.changes
            .iter()
            .map(|r| {
                row(
                    format!("{}: {} → {}", r.op, r.old, r.new),
                    format!("{} · {} · {}", r.scope, when(r.at, now), r.how),
                    ().into_any(),
                )
            })
            .collect_view()
            .into_any()
    };
    let body = view! {
        <form method="get" action=url("/log") class="tools">
            {select("name", "Watcher", &names, &q.name)}
            {select("op", "Action", &ops, &q.op)}
            {select("status", "Result", &statuses, &q.status)}
            <button class="btn" type="submit">"Show"</button>
            <a class="btn" href=refresh>"Refresh"</a>
        </form>
        {section(
            "Watchers",
            None,
            view! {
                {if a.actions.is_empty() {
                    nothing("Nothing here.")
                } else {
                    a.actions.iter().map(|r| action_row(r, now)).collect_view().into_any()
                }}
                <p>{older}</p>
            }
                .into_any(),
        )}
        {section("Asked you", None, asked)}
        {section("Permission changes", None, changes)}
    };
    document(
        c,
        "Log",
        "Log",
        "What was done, asked and changed.".to_string(),
        LOG_TOUR,
        body.into_any(),
    )
}

// ---- Flows ----------------------------------------------------------------------------------------------

const FLOWS_TOUR: Tour = &[
    (
        "One card per watcher.",
        "Status, what starts it, which tools its AI step has, its daily limits and what you allowed with buttons.",
    ),
    ("Pause, turn on.", "Pausing and turning on happen at once."),
    (
        "Where its messages go.",
        "The main chat, or a topic of its own private chat.",
    ),
    (
        "The graph.",
        "The node editor comes later. Today this list is read-only apart from those switches.",
    ),
];

pub fn flows(c: &Chrome, ws: &[Watcher], topics: &Topics, open: &str) -> String {
    let now = c.now;
    let cards = if ws.is_empty() {
        nothing("None yet. Ask Ampi for one.")
    } else {
        ws.iter()
            .map(|w| {
                let profile = profile_of(&w.scope).unwrap_or("");
                let mut places: Vec<(String, String)> = vec![(String::new(), "Main chat".to_string())];
                places.extend(
                    topics
                        .topics
                        .iter()
                        .filter(|t| t.private && !t.scope.ends_with("/0") && !profile.is_empty() && profile_of(&t.scope) == Some(profile))
                        .map(|t| (t.scope.clone(), if t.title.is_empty() { t.place.clone() } else { t.title.clone() })),
                );
                let grants = w
                    .grants
                    .iter()
                    .map(|g| {
                        let to: Vec<String> = g.route.values().map(ToString::to_string).filter(|s| !s.is_empty()).collect();
                        if to.is_empty() { g.op.clone() } else { format!("{} ({})", g.op, to.join(" / ")) }
                    })
                    .collect::<Vec<_>>()
                    .join(", ");
                let switch = if w.status == "paused" {
                    if w.resume_waiting {
                        tag("waits for your Approve".to_string(), false)
                    } else {
                        button_form(c, "/resume", &[("scope", w.scope.clone())], "Turn on", "primary")
                    }
                } else {
                    button_form(c, "/pause", &[("scope", w.scope.clone())], "Pause", "")
                };
                let deliver_note = if w.deliver_waiting.to_string().is_empty() { String::new() } else { "a change waits for your Approve".to_string() };
                let deliver = view! {
                    <form method="post" action=url("/deliver") class="inline">
                        <input type="hidden" name="csrf" value=c.csrf.clone()/>
                        {hidden("scope", &w.scope)}
                        {select("topic", "Its messages go to", &places, &w.deliver)}
                        <button class="btn" type="submit">"Move"</button>
                    </form>
                };
                view! {
                    <details class="card" open=w.scope == open>
                        <summary>
                            <span class=dot(&w.status)></span>
                            <b>{w.name.clone()}</b>
                            <span class="note">{format!("{} · {} risk · {} today", w.status, w.risk, w.actions_today)}</span>
                        </summary>
                        <p class="note">{w.description.clone()}</p>
                        {row("Runs".to_string(), if w.triggers.is_empty() { "when you ask".to_string() } else { w.triggers.join("; ") }, ().into_any())}
                        {row("Last acted".to_string(), when(w.last, now), ().into_any())}
                        {row("Its AI step's tools".to_string(), if w.tools.is_empty() { "none".to_string() } else { w.tools.join(", ") }, ().into_any())}
                        {row(
                            "A day at most".to_string(),
                            format!(
                                "{} runs, {} AI calls, {} actions",
                                w.limits.runs_per_day,
                                w.limits.llm_calls_per_day,
                                w.limits.actions_per_day,
                            ),
                            ().into_any(),
                        )}
                        {row("Its messages, reports and requests go to".to_string(), deliver_note, deliver.into_any())}
                        {row("Allowed with buttons in Telegram".to_string(), if grants.is_empty() { "nothing".to_string() } else { grants }, ().into_any())}
                        <div class="actions">
                            {switch}
                            <a class="btn" href=link("/adapters", &[("scope", &w.scope)])>"What it may do"</a>
                            <a class="btn" href=link("/log", &[("name", &w.name)])>"What it did"</a>
                        </div>
                    </details>
                }
                .into_any()
            })
            .collect_view()
            .into_any()
    };
    let sub = format!("{} watcher(s)", ws.len());
    document(c, "Flows", "Flows", sub, FLOWS_TOUR, cards)
}

// ---- Adapters ------------------------------------------------------------------------------------------

const ADAPTERS_TOUR: Tour = &[
    (
        "Where.",
        "Everywhere, one topic or one watcher. A topic can only be stricter than Everywhere.",
    ),
    (
        "Usual, Ask, Report, Off.",
        "Usual is the built-in rule. Report does it and tells you afterwards. Off means it does not work there.",
    ),
    (
        "Looser waits for you.",
        "What you save applies at once, looser or stricter. Telegram tells you what changed.",
    ),
    (
        "Save per adapter.",
        "Each adapter has its own Save; the rows you did not touch are not sent.",
    ),
];

pub struct AdapterQuery {
    pub q: String,
    pub mine: bool,
}

fn rank(m: &str) -> i32 {
    match m {
        "off" => 0,
        "ask" => 1,
        "default" => 2,
        "report" => 3,
        _ => 4,
    }
}

/// One switch: `old.<id>` holds the value the row was rendered with, `m.<id>` the choice.
fn switch(id: &str, label: &str, mode: &str, allowed: &[String], choices: &[&str]) -> AnyView {
    let shown: Vec<&str> = choices
        .iter()
        .copied()
        .filter(|m| allowed.iter().any(|a| a == m) || *m == mode)
        .collect();
    view! {
        <div class="seg" role="radiogroup" aria-label=label.to_string()>
            {hidden(&format!("old.{id}"), mode)}
            {shown
                .iter()
                .map(|m| {
                    view! {
                        <label class="opt">
                            <input type="radio" name=format!("m.{id}") value=m.to_string() checked=*m == mode/>
                            <span>{mode_word(m).to_string()}</span>
                        </label>
                    }
                })
                .collect_view()}
        </div>
    }
    .into_any()
}

#[allow(clippy::too_many_arguments)]
fn op_row(
    id: &str,
    label: &str,
    note: String,
    mode: &str,
    allowed: &[String],
    effective: Option<&str>,
    waiting: Option<&String>,
    choices: &[&str],
) -> AnyView {
    let held = match effective {
        Some(e) if e != mode && rank(e) < rank(mode) => {
            format!(" · now {}, by a wider setting", mode_word(e).to_lowercase())
        }
        _ => String::new(),
    };
    let wait = waiting
        .map(|w| format!(" · waiting for your Approve: {}", mode_word(w)))
        .unwrap_or_default();
    view! {
        <div class="oprow">
            <div class="k">{label.to_string()}<small>{format!("{note}{held}{wait}")}</small></div>
            {switch(id, label, mode, allowed, choices)}
        </div>
    }
    .into_any()
}

pub fn adapters(
    c: &Chrome,
    a: &Abilities,
    places: &[(String, String)],
    q: &AdapterQuery,
) -> String {
    let needle = q.q.to_lowercase();
    let watcher = a.scope.starts_with("watcher:");
    let scope_field = ("scope", a.scope.clone());
    let save = |adapter: &str, body: AnyView| -> AnyView {
        view! {
            <form method="post" action=url("/set")>
                <input type="hidden" name="csrf" value=c.csrf.clone()/>
                {hiddens(std::slice::from_ref(&scope_field))}
                {hidden("adapter", adapter)}
                {body}
                <div class="actions"><button class="btn primary" type="submit">"Save"</button></div>
            </form>
        }
        .into_any()
    };
    let top = if watcher {
        ().into_any()
    } else {
        let modes: Vec<String> = ["off", "ask", "default"]
            .iter()
            .map(ToString::to_string)
            .collect();
        let body = op_row(
            "changes.*",
            "Everything that changes something",
            "Sending, deleting, booking, editing, alarms, filling in your details. Not the web browser or workspace files.".to_string(),
            &a.changes,
            &modes,
            None,
            None,
            &MODES,
        );
        section("Changes", None, save("changes", body))
    };
    let mut cards: Vec<AnyView> = Vec::new();
    for ad in &a.adapters {
        let hit = |o: &crate::model::AbilityOp| {
            needle.is_empty()
                || format!("{} {} {}", o.op, o.label, ad.name)
                    .to_lowercase()
                    .contains(&needle)
        };
        let mine_op = |o: &crate::model::AbilityOp| !q.mine || o.mode != "default";
        let mut ops: Vec<&crate::model::AbilityOp> =
            ad.ops.iter().filter(|o| hit(o) && mine_op(o)).collect();
        ops.sort_by(|x, y| y.write.cmp(&x.write).then_with(|| x.op.cmp(&y.op)));
        let whole = (needle.is_empty() || ad.name.to_lowercase().contains(&needle))
            && (!q.mine || ad.mode != "default");
        if (ops.is_empty() && !whole) || (ad.ops.is_empty() && !ad.never.is_empty()) {
            continue;
        }
        let n = ad.ops.iter().filter(|o| o.mode != "default").count();
        let summary_tag = if ad.mode == "off" {
            tag("off".to_string(), true)
        } else if n > 0 {
            tag(format!("{n} set"), false)
        } else {
            ().into_any()
        };
        let mut rows: Vec<AnyView> = Vec::new();
        if whole || !ops.is_empty() {
            let note = if ad.modes.iter().any(|m| m == "ask") {
                "Off: nothing of it works here. Ask: every change of it asks."
            } else {
                "Off: nothing of it works here."
            };
            rows.push(op_row(
                &format!("{}.*", ad.adapter),
                &format!("All of {}", ad.name),
                note.to_string(),
                &ad.mode,
                &ad.modes,
                None,
                a.waiting.get(&format!("{}.*", ad.adapter)),
                &MODES,
            ));
        }
        for o in ops {
            let label = if o.label.is_empty() { &o.op } else { &o.label };
            let note = if o.label.is_empty() {
                o.rule.clone()
            } else {
                format!("{} · {}", o.rule, o.op)
            };
            rows.push(op_row(
                &o.op,
                label,
                note,
                &o.mode,
                &o.modes,
                o.now.as_deref(),
                a.waiting.get(&o.op),
                &MODES,
            ));
        }
        if !ad.never.is_empty() {
            rows.push(
                view! { <p class="note">{format!("Never here: {}", ad.never.join(", "))}</p> }
                    .into_any(),
            );
        }
        let inner = save(&ad.adapter, rows.into_iter().collect_view().into_any());
        cards.push(
            view! {
                <details class="card" open=!needle.is_empty() || q.mine>
                    <summary><b>{ad.name.clone()}</b>{summary_tag}</summary>
                    {inner}
                </details>
            }
            .into_any(),
        );
    }
    let list = if cards.is_empty() {
        nothing(if q.mine {
            "Nothing is set here."
        } else {
            "Nothing matches."
        })
    } else {
        cards.into_iter().collect_view().into_any()
    };
    let body = view! {
        <form method="get" action=url("/adapters") class="tools">
            {select("scope", "Where", places, &a.scope)}
            <input type="search" name="q" placeholder="Find an action" aria-label="Find an action" value=q.q.clone()/>
            <label class="check">
                <input type="checkbox" name="mine" value="1" checked=q.mine/>
                "Only what I set"
            </label>
            <button class="btn" type="submit">"Show"</button>
        </form>
        {top}
        {list}
    };
    let here = places
        .iter()
        .find(|(v, _)| *v == a.scope)
        .map(|(_, t)| t.clone())
        .unwrap_or_else(|| a.scope.clone());
    document(
        c,
        "Adapters",
        "Adapters",
        here,
        ADAPTERS_TOUR,
        body.into_any(),
    )
}

// ---- Setup, Topics, Given, Phone -------------------------------------------------------------------

const SETUP_TOUR: Tour = &[
    (
        "What is wired.",
        "Accounts, what Ampi may do, what runs by itself, and where each thing is changed.",
    ),
    (
        "Topics, Info, Given, Phone.",
        "The tabs hold the things you can change here: roles, your personal info, standing permissions and Ampi's phone.",
    ),
    (
        "The rest.",
        "Each row says where it is changed: the server, Telegram or the companion app.",
    ),
];

pub fn setup(c: &Chrome, o: &Overview) -> String {
    let sections = o
        .sections
        .iter()
        .map(|s| {
            let rows = if s.rows.is_empty() {
                nothing("Nothing.")
            } else {
                s.rows
                    .iter()
                    .map(|r| {
                        let t = if r.now.is_empty() {
                            r.what.clone()
                        } else {
                            format!("{}: {}", r.what, r.now)
                        };
                        row(t, format!("Change: {}", r.place), ().into_any())
                    })
                    .collect_view()
                    .into_any()
            };
            section(&s.title, None, rows)
        })
        .collect_view();
    let body = view! { {setup_tabs("setup")} {sections} };
    document(
        c,
        "Setup",
        "Setup",
        "What is wired, and where to change it.".to_string(),
        SETUP_TOUR,
        body.into_any(),
    )
}

const TOPICS_TOUR: Tour = &[
    (
        "A topic is a conversation.",
        "One shows up here once you wrote in it.",
    ),
    (
        "Role.",
        "Your instructions for Ampi in that topic. A new role applies at once.",
    ),
    (
        "Limits.",
        "Opens Adapters for that topic. Forget works only for a topic with no role, no limits and no watchers.",
    ),
];

pub fn topics(c: &Chrome, t: &Topics) -> String {
    let now = c.now;
    let list = if t.topics.is_empty() {
        nothing("None yet. A conversation shows up here once you wrote in it.")
    } else {
        t.topics
            .iter()
            .map(|t| {
                let mut tags: Vec<AnyView> = Vec::new();
                if !t.changes.is_empty() && t.changes != "default" {
                    tags.push(tag(format!("changes: {}", mode_word(&t.changes).to_lowercase()), t.changes == "off"));
                }
                tags.extend(t.off.iter().map(|o| tag(format!("{o} off"), true)));
                let waiting = match t.waiting.get("role") {
                    Some(w) => view! { <p class="warn">{format!("Waiting for your Approve: {w}")}</p> }.into_any(),
                    None => ().into_any(),
                };
                let forget = if t.set > 0 || !t.role.is_empty() || !t.watchers.is_empty() {
                    ().into_any()
                } else {
                    twice(c, "/forget", &[("scope", t.scope.clone())], "Forget", "Yes, forget it")
                };
                let note = format!(
                    "{} · last used {}{}",
                    t.place,
                    when(t.seen, now),
                    if t.watchers.is_empty() { String::new() } else { format!(" · watchers: {}", t.watchers.join(", ")) }
                );
                view! {
                    <details class="card">
                        <summary><b>{if t.title.is_empty() { t.place.clone() } else { t.title.clone() }}</b>{tags.into_iter().collect_view()}</summary>
                        <p class="note">{note}</p>
                        <form method="post" action=url("/role") class="stack">
                            <input type="hidden" name="csrf" value=c.csrf.clone()/>
                            {hidden("scope", &t.scope)}
                            <textarea name="role" maxlength="1000" rows="4" aria-label="Role" placeholder="e.g. You keep my household budget. Answer in two lines.">{t.role.clone()}</textarea>
                            <div class="actions"><button class="btn primary" type="submit">"Save role"</button></div>
                        </form>
                        {waiting}
                        <div class="actions">
                            <a class="btn" href=link("/adapters", &[("scope", &t.scope)])>"Limits"</a>
                            {forget}
                        </div>
                    </details>
                }
            })
            .collect_view()
            .into_any()
    };
    let body = view! { {setup_tabs("topics")} {list} };
    document(
        c,
        "Topics",
        "Topics",
        "Where she works, and how.".to_string(),
        TOPICS_TOUR,
        body.into_any(),
    )
}

const INFO_TOUR: Tour = &[
    (
        "What she knows of you.",
        "You, your places, cards and notes, each under a short name. She uses “me” and “home” when you don't name one, and fills forms from here once you approve.",
    ),
    (
        "Places.",
        "A new address is looked up on Google Maps, unless you type a location. Home's timezone sets your schedules.",
    ),
    (
        "Cards.",
        "Number and CVC go in and never come out, to Ampi or to this page. Leave them empty to keep them.",
    ),
    (
        "May ask to see it.",
        "She can ask for the text of an entry, and you approve each time. Off: it can still go into forms you approve.",
    ),
    (
        "Rename, delete.",
        "Both drop the entry's site permissions. Watchers that use the old name lose it.",
    ),
];

/// The personal info types, with the word on their Add button.
const KINDS: [(&str, &str); 4] = [
    ("person", "Person"),
    ("place", "Place"),
    ("card", "Card"),
    ("note", "Note"),
];

/// One labelled text field of an entry (`f.NAME`). Nothing here is for the browser to remember.
fn info_field(e: &InfoEntry, name: &str, label: &str, max: &str, hint: &str) -> AnyView {
    let secret = e.kind == "card" && matches!(name, "number" | "cvc");
    let stored = e.fields.get(name).cloned().unwrap_or_default();
    let (value, hint) = match (secret, e.rev.is_empty()) {
        (true, false) if name == "number" => (String::new(), stored),
        (true, false) => (String::new(), "stored".to_string()),
        (true, true) => (String::new(), hint.to_string()),
        (false, _) => (stored, hint.to_string()),
    };
    view! {
        <label class="field">
            <span>{label.to_string()}</span>
            <input type="text" name=format!("f.{name}") value=value maxlength=max.to_string() placeholder=hint autocomplete="off"/>
        </label>
    }
    .into_any()
}

fn info_switch(name: &str, label: &str, on: bool) -> AnyView {
    view! {
        <label class="check">
            <input type="checkbox" name=name.to_string() value="1" checked=on/>
            {label.to_string()}
        </label>
    }
    .into_any()
}

/// The form of one entry; an empty `rev` means a new one.
fn info_form(c: &Chrome, e: &InfoEntry) -> AnyView {
    let new = e.rev.is_empty();
    let fields: &[(&str, &str, &str, &str)] = match e.kind.as_str() {
        "person" => &[
            ("name", "Full name", "120", ""),
            ("email", "Email", "200", ""),
            ("phone", "Phone", "30", "+358 40 1234567"),
            ("birthday", "Birthday", "10", "YYYY-MM-DD"),
        ],
        "place" => &[
            ("company", "Company", "120", ""),
            ("line1", "Street address", "120", ""),
            ("line2", "Apartment, floor", "120", ""),
            ("postal", "Postal code", "12", ""),
            ("city", "City", "80", ""),
            ("region", "Region", "80", ""),
            ("country", "Country", "2", "FI"),
            ("location", "Location", "40", "60.1699,24.9384"),
            ("timezone", "Timezone", "60", "Europe/Helsinki"),
        ],
        "card" => &[
            ("label", "Label", "60", "Groceries"),
            ("number", "Card number", "25", ""),
            ("exp", "Expires", "7", "MM/YY"),
            ("cvc", "CVC", "4", ""),
            ("holder", "Name on the card", "120", ""),
        ],
        _ => &[],
    };
    let inputs = fields
        .iter()
        .map(|(n, l, max, hint)| info_field(e, n, l, max, hint))
        .collect_view();
    let note = if e.kind == "note" {
        let text = e.fields.get("text").cloned().unwrap_or_default();
        view! { <textarea name="f.text" maxlength="500" rows="3" aria-label="Note">{text}</textarea> }
            .into_any()
    } else {
        ().into_any()
    };
    let switches = match e.kind.as_str() {
        "card" if e.default => ().into_any(),
        "card" => info_switch("default", "Pay with this one by default", false),
        kind => {
            let search = if kind == "place" {
                info_switch("search", "Searches and routes may start here", e.search)
            } else {
                ().into_any()
            };
            view! { {search} {info_switch("revealable", "Ampi may ask to see it", e.revealable)} }
                .into_any()
        }
    };
    let delete = if new {
        ().into_any()
    } else {
        twice(
            c,
            "/infodelete",
            &[("entry", e.name.clone()), ("rev", e.rev.clone())],
            "Delete",
            "Yes, delete it",
        )
    };
    view! {
        <form method="post" action=url("/infosave") class="stack" autocomplete="off">
            <input type="hidden" name="csrf" value=c.csrf.clone()/>
            {hiddens(&[("entry", e.name.clone()), ("kind", e.kind.clone()), ("rev", e.rev.clone())])}
            <div class="fields">
                <label class="field">
                    <span>"Short name"</span>
                    <input type="text" name="name" value=e.name.clone() maxlength="31" required=true pattern="[a-z][a-z0-9\\-]*"
                        placeholder="gym" title="Lowercase letters, digits and -" autocomplete="off"/>
                </label>
                {inputs}
            </div>
            {note}
            {switches}
            <button class="btn primary" type="submit">{if new { "Add" } else { "Save" }}</button>
        </form>
        <div class="actions">{delete}</div>
    }
    .into_any()
}

pub fn info(c: &Chrome, i: &Info, open: &str, add: &str) -> String {
    let adding = KINDS.iter().find(|(k, _)| *k == add).map(|(k, word)| {
        let e = InfoEntry {
            kind: k.to_string(),
            search: true,
            revealable: true,
            ..Default::default()
        };
        section(
            &format!("New {}", word.to_lowercase()),
            None,
            info_form(c, &e),
        )
    });
    let buttons = KINDS
        .iter()
        .map(|(k, word)| view! { <a class="btn" href=link("/info", &[("add", k)])>{format!("+ {word}")}</a> })
        .collect_view();
    let list = if i.entries.is_empty() {
        nothing("She knows nothing about you. Mysterious.")
    } else {
        i.entries
            .iter()
            .map(|e| {
                let mut tags = vec![tag(e.kind.clone(), false)];
                if e.default {
                    tags.push(tag("default".to_string(), false));
                }
                view! {
                    <details class="card" open=e.name == open>
                        <summary><b>{e.name.clone()}</b>{tags}</summary>
                        {info_form(c, e)}
                    </details>
                }
            })
            .collect_view()
            .into_any()
    };
    let body = view! {
        {setup_tabs("info")}
        <div class="tools">{buttons}</div>
        {adding}
        {list}
    };
    document(
        c,
        "Info",
        "Info",
        "What she may fill in for you.".to_string(),
        INFO_TOUR,
        body.into_any(),
    )
}

const GIVEN_TOUR: Tour = &[
    (
        "Standing permissions.",
        "Everything you allowed once and that still holds: in Telegram, on websites, for watchers.",
    ),
    ("Remove.", "Takes it back at once. It asks twice."),
    (
        "Report is elsewhere.",
        "Actions you set to Report for a watcher are under Adapters.",
    ),
];

pub fn given(c: &Chrome, g: &Given) -> String {
    let now = c.now;
    let titles = [
        ("telegram", "Writing in Telegram as you"),
        ("site", "Filling in your details on websites"),
        ("watcher", "Watchers, with buttons in Telegram"),
    ];
    let sections = titles
        .iter()
        .map(|(kind, title)| {
            let rows: Vec<AnyView> = g
                .given
                .iter()
                .filter(|r| r.kind == *kind)
                .map(|r| {
                    let key = serde_json::to_string(&r.key).unwrap_or_default();
                    let note = match r.until {
                        Some(u) => format!("until {}", when(Some(u), now)),
                        None => "until the watcher changes".to_string(),
                    };
                    row(
                        r.what.clone(),
                        note,
                        twice(
                            c,
                            "/revoke",
                            &[("kind", r.kind.clone()), ("key", key)],
                            "Remove",
                            "Yes, remove",
                        ),
                    )
                })
                .collect();
            let body = if rows.is_empty() {
                nothing("Nothing.")
            } else {
                rows.into_iter().collect_view().into_any()
            };
            section(title, None, body)
        })
        .collect_view();
    let body = view! { {setup_tabs("given")} {sections} };
    document(
        c,
        "Given",
        "Given",
        "What you let her do, still standing.".to_string(),
        GIVEN_TOUR,
        body.into_any(),
    )
}

const PHONE_TOUR: Tour = &[
    (
        "Off, Read, Ask, Full.",
        "Off: Ampi neither sees nor touches the app. Read: she may read its screens. Ask: each change asks you. Full: changes without asking in your own chat.",
    ),
    ("Every other app.", "The mode a new app starts with."),
    (
        "Another app.",
        "Name its package, like com.wolt.android, and pick a mode.",
    ),
    (
        "Only on the box.",
        "The last two rows live in config.toml, which only root can change.",
    ),
];

pub fn phone(c: &Chrome, p: &Phone) -> String {
    if !p.configured {
        let body = view! { {setup_tabs("phone")} {nothing("Ampi's phone isn't set up on this box ([device] in config.toml; docs/DEVICE.md).")} };
        return document(
            c,
            "Phone",
            "Phone",
            "Her own, not yours.".to_string(),
            PHONE_TOUR,
            body.into_any(),
        );
    }
    let allowed: Vec<String> = PHONE_MODES.iter().map(ToString::to_string).collect();
    let wait = |app: &str| {
        p.waiting
            .get(app)
            .map(|w| format!("waiting for your Approve in Telegram: {}", mode_word(w)))
            .unwrap_or_default()
    };
    let mut rows: Vec<AnyView> = Vec::new();
    rows.push(row(
        "Every other app".to_string(),
        if wait("*").is_empty() {
            "a new app starts here".to_string()
        } else {
            wait("*")
        },
        switch(
            "*",
            "Mode for every other app",
            &p.default,
            &allowed,
            &PHONE_MODES,
        ),
    ));
    for a in &p.apps {
        let notes: Vec<String> = [
            if !a.label.is_empty() && a.label != a.app {
                a.app.clone()
            } else {
                String::new()
            },
            if a.system {
                "system app".to_string()
            } else {
                String::new()
            },
            if a.from == "box" {
                "set on the box".to_string()
            } else {
                String::new()
            },
            if a.explicit {
                String::new()
            } else {
                "as every other app".to_string()
            },
            a.note.clone(),
            wait(&a.app),
        ]
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect();
        let name = if a.label.is_empty() {
            a.app.clone()
        } else {
            a.label.clone()
        };
        let right = if a.never {
            tag("never used: it acts on its own later".to_string(), true)
        } else {
            switch(
                &a.app,
                &format!("Mode for {name}"),
                &a.mode,
                &allowed,
                &PHONE_MODES,
            )
        };
        rows.push(row(name, notes.join(" · "), right));
    }
    let known = if p.known {
        ().into_any()
    } else {
        view! { <p class="note">"Only apps with a setting are listed. Ask Ampi for “device apps” to list every app on her phone here."</p> }.into_any()
    };
    let modes: Vec<(String, String)> = PHONE_MODES
        .iter()
        .map(|m| (m.to_string(), mode_word(m).to_string()))
        .collect();
    let body = view! {
        {setup_tabs("phone")}
        {section(
            "Apps",
            None,
            view! {
                {known}
                <form method="post" action=url("/phoneset")>
                    <input type="hidden" name="csrf" value=c.csrf.clone()/>
                    {rows.into_iter().collect_view()}
                    <div class="actions"><button class="btn primary" type="submit">"Save"</button></div>
                </form>
            }
                .into_any(),
        )}
        {section(
            "Another app",
            None,
            view! {
                <form method="post" action=url("/phoneset") class="inline">
                    <input type="hidden" name="csrf" value=c.csrf.clone()/>
                    <input type="text" name="app" placeholder="com.example.app" aria-label="Package name" autocomplete="off" spellcheck="false"/>
                    {select("mode", "Mode", &modes, "ask")}
                    <button class="btn" type="submit">"Set"</button>
                </form>
            }
                .into_any(),
        )}
        {section(
            "Set on the box only",
            None,
            view! {
                {row(
                    "Your fingerprint for approvals".to_string(),
                    "approvals also need it on your own phone (the Ampi app)".to_string(),
                    tag(if p.confirm_on_phone { "On" } else { "Off" }.to_string(), !p.confirm_on_phone),
                )}
                {row(
                    "Ampi's own chat in Telegram".to_string(),
                    "never touched on her phone; recognised by these names".to_string(),
                    view! { <span>{if p.guard.is_empty() { "not set".to_string() } else { p.guard.join(", ") }}</span> }.into_any(),
                )}
            }
                .into_any(),
        )}
    };
    document(
        c,
        "Phone",
        "Phone",
        "Her own, not yours.".to_string(),
        PHONE_TOUR,
        body.into_any(),
    )
}
