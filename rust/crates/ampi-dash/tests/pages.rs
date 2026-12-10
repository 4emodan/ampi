#![cfg(target_os = "linux")]
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::type_complexity)]
//! Every route in every state: clean HTML (parsed, not grepped), headers, links that resolve, hostile data as text.

mod common;

use ampi_dash::app::{GET_ROUTES, POST_ROUTES};
use common::*;
use http::StatusCode;
use serde_json::json;

const PAGES: &[&str] = &[
    "/",
    "/log",
    "/log?name=w&op=o&status=done&before=12",
    "/flows",
    "/adapters",
    "/adapters?scope=watcher%3Ap%2Fw1&q=op&mine=1",
    "/setup",
    "/topics",
    "/given",
    "/phone",
    "/request?id=130",
    "/info",
    "/info?e=home",
    "/info?add=place",
    "/info?add=card",
];

fn hostile_set() -> Vec<String> {
    vec![
        "Quiet text".to_string(),
        CORPUS[0].to_string(),
        CORPUS[1].to_string(),
        format!("\u{202E}rtl {}", "x".repeat(5000)),
    ]
}

#[tokio::test]
async fn every_page_is_clean_with_headers_and_hostile_text_stays_text() {
    for t in hostile_set() {
        let site = Site::new(daemon(&t, "watcher:p/w1"));
        for path in PAGES {
            let what = format!("{path} with {:?}", t.chars().take(12).collect::<String>());
            let r = site.get(path).await;
            assert_eq!(r.status, StatusCode::OK, "{what}");
            assert_clean(&what, &r);
            assert_headers(&what, &r);
            assert!(r.header("content-type").starts_with("text/html"));
            if t.starts_with("<script>") {
                let text = text_of(&r.doc());
                assert!(
                    text.contains("<script>alert(1)</script>"),
                    "{what}: the text is shown as text"
                );
            }
            if t.starts_with("<img") {
                assert!(
                    text_of(&r.doc()).contains("<img src=x onerror=alert(1)>"),
                    "{what}"
                );
            }
            // every page has Sign out as a POST with a token (P19) and the FORMS policy
            let doc = r.doc();
            let out: Vec<_> = doc
                .select(&sel("form[action='/ampi/logout'] input[name=csrf]"))
                .collect();
            assert_eq!(out.len(), 1, "{what}: Sign out");
            assert!(
                r.header("content-security-policy")
                    .contains("form-action 'self'"),
                "{what}"
            );
        }
    }
}

#[tokio::test]
async fn every_state_without_a_session_or_with_errors_is_clean() {
    let site = Site::new(plain_daemon());
    let seen = vec![
        (
            "signed out",
            site.get_with("/", &[]).await,
            StatusCode::UNAUTHORIZED,
        ),
        (
            "login form",
            site.get_with(&format!("/login?k={KEY}"), &[]).await,
            StatusCode::OK,
        ),
        (
            "login bad key",
            site.get_with("/login?k=short", &[]).await,
            StatusCode::UNAUTHORIZED,
        ),
        (
            "login no key",
            site.get_with("/login", &[]).await,
            StatusCode::UNAUTHORIZED,
        ),
        (
            "login two keys",
            site.get_with(&format!("/login?k={KEY}&k={KEY}"), &[]).await,
            StatusCode::UNAUTHORIZED,
        ),
        (
            "404",
            site.get_with("/nope", &[]).await,
            StatusCode::NOT_FOUND,
        ),
        (
            "404 signed in",
            site.get("/api/home").await,
            StatusCode::NOT_FOUND,
        ),
        (
            "refused host",
            site.get_with("/", &[("host", "evil.test")]).await,
            StatusCode::MISDIRECTED_REQUEST,
        ),
    ];
    for (what, r, status) in &seen {
        assert_eq!(r.status, *status, "{what}");
        assert_clean(what, r);
        assert_headers(what, r);
    }
    for (what, text, status) in [
        (
            "409",
            json!({"ok": false, "error": CORPUS[0]}),
            StatusCode::CONFLICT,
        ),
        (
            "502",
            json!({"ok": true, "watchers": "not a list"}),
            StatusCode::BAD_GATEWAY,
        ),
        (
            "signed out by the daemon",
            json!({"ok": false, "error": "signed out: send /dashboard to Ampi"}),
            StatusCode::UNAUTHORIZED,
        ),
    ] {
        let reply = text.clone();
        let site = Site::new(move |_| Reply::Json(reply.clone()));
        let r = site.get("/flows").await;
        assert_eq!(r.status, status, "{what}");
        assert_clean(what, &r);
        assert_headers(what, &r);
        if what == "409" {
            assert!(text_of(&r.doc()).contains("<script>alert(1)</script>"));
        }
    }
    for (what, down, status) in [
        ("down", true, StatusCode::SERVICE_UNAVAILABLE),
        ("closed", false, StatusCode::SERVICE_UNAVAILABLE),
    ] {
        let site = Site::new(|_| Reply::Close);
        if down {
            site.fake.stop().await;
        }
        let r = site.get("/").await;
        assert_eq!(r.status, status, "{what}");
        assert_clean(what, &r);
        assert_headers(what, &r);
    }
}

#[tokio::test]
async fn cross_site_navigation_is_rendered_signed_out() {
    let site = Site::new(plain_daemon());
    let c = Site::cookie();
    let r = site
        .get_with(
            "/",
            &[
                ("cookie", &c),
                ("sec-fetch-site", "cross-site"),
                ("sec-fetch-mode", "navigate"),
                ("sec-fetch-dest", "document"),
            ],
        )
        .await;
    assert_eq!(r.status, StatusCode::UNAUTHORIZED);
    assert!(site.fake.requests().is_empty(), "no daemon call");
    let r = site
        .get_with(
            "/",
            &[
                ("cookie", &c),
                ("sec-fetch-site", "cross-site"),
                ("sec-fetch-mode", "no-cors"),
            ],
        )
        .await;
    assert_eq!(r.status, StatusCode::FORBIDDEN);
}

fn walk(what: &str, r: &Resp) {
    let doc = r.doc();
    let known = |p: &str, post: bool| {
        let path = p
            .strip_prefix("/ampi")
            .unwrap_or_else(|| panic!("{what}: {p} has no /ampi/ prefix"));
        assert!(path.starts_with('/'), "{what}: {p}");
        let path = path.split('?').next().unwrap_or("");
        let table = if post { POST_ROUTES } else { GET_ROUTES };
        assert!(table.contains(&path), "{what}: {p} is not a known route");
    };
    for a in doc.select(&sel("a[href]")) {
        known(a.value().attr("href").unwrap(), false);
    }
    for l in doc.select(&sel("link[href]")) {
        known(l.value().attr("href").unwrap(), false);
    }
    for f in doc.select(&sel("form")) {
        let action = f
            .value()
            .attr("action")
            .unwrap_or_else(|| panic!("{what}: a form without action"));
        let post = f
            .value()
            .attr("method")
            .is_some_and(|m| m.eq_ignore_ascii_case("post"));
        known(action, post);
    }
}

#[tokio::test]
async fn every_link_and_form_action_resolves_to_a_known_route() {
    for t in hostile_set() {
        let site = Site::new(daemon(&t, "watcher:p/w&x#y?\"z javascript:1"));
        for path in PAGES {
            walk(path, &site.get(path).await);
        }
        walk("signed out", &site.get_with("/", &[]).await);
        walk(
            "login",
            &site.get_with(&format!("/login?k={KEY}"), &[]).await,
        );
        walk("404", &site.get_with("/nope", &[]).await);
    }
}

#[tokio::test]
async fn old_python_pages_redirect_to_the_new_ones() {
    let site = Site::new(plain_daemon());
    for (old, new) in [
        ("/abilities", "/ampi/adapters"),
        ("/watchers", "/ampi/flows"),
        ("/activity", "/ampi/log"),
        ("/home", "/ampi/"),
    ] {
        let r = site.get_with(old, &[]).await;
        assert_eq!(r.status, StatusCode::SEE_OTHER, "{old}");
        assert_eq!(r.location(), new);
        assert_headers(old, &r);
    }
}

#[tokio::test]
async fn hostile_values_in_links_and_hidden_fields_round_trip() {
    let nasty = "watcher:p/w&x#y?\"z javascript:1";
    let site = Site::new(daemon("t", nasty));

    // The watcher's scope and name land in hrefs (percent-encoded) and in hidden fields (escaped).
    let flows = site.get("/flows").await;
    assert_clean("flows", &flows);
    let doc = flows.doc();
    let href = doc
        .select(&sel("a[href^='/ampi/adapters?']"))
        .next()
        .and_then(|a| a.value().attr("href"))
        .unwrap()
        .to_string();
    assert!(
        !href.contains('"') && !href.contains(' ') && !href.contains("javascript:"),
        "{href}"
    );
    let query = href.split_once('?').unwrap().1;
    let pairs: Vec<(String, String)> = serde_urlencoded::from_str(query).unwrap();
    assert_eq!(pairs, vec![("scope".to_string(), nasty.to_string())]);
    let hidden: Vec<_> = doc
        .select(&sel("form[action='/ampi/resume'] input[name=scope]"))
        .filter_map(|e| e.value().attr("value"))
        .collect();
    assert_eq!(hidden, vec![nasty]);

    // Following the link sends the very same text to the daemon.
    site.fake.clear();
    let r = site.get(&href.replacen("/ampi", "", 1)).await;
    assert_eq!(r.status, StatusCode::OK);
    let asked = site.fake.requests();
    assert_eq!(asked[0]["cmd"], "hub.abilities");
    assert_eq!(asked[0]["scope"], nasty);
    // ... and the adapters page's own hidden scope and select carry it too.
    let doc = r.doc();
    let hidden: Vec<_> = doc
        .select(&sel("form[action='/ampi/set'] input[name=scope]"))
        .filter_map(|e| e.value().attr("value"))
        .collect();
    assert!(
        !hidden.is_empty() && hidden.iter().all(|h| *h == nasty),
        "{hidden:?}"
    );

    // Posting the hidden field back reaches the daemon unchanged.
    site.fake.clear();
    let r = site.post("/resume", &[("scope", nasty)]).await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);
    assert_eq!(site.fake.requests()[0]["scopes"], json!([nasty]));

    // The log's name filter: a name with every nasty character, through href and back.
    let name = "n&a#m?e\" javascript:x";
    let site = Site::new(daemon(name, "watcher:p/w1"));
    let flows = site.get("/flows").await;
    let doc = flows.doc();
    let href = doc
        .select(&sel("a[href^='/ampi/log?']"))
        .next()
        .and_then(|a| a.value().attr("href"))
        .unwrap()
        .to_string();
    let pairs: Vec<(String, String)> =
        serde_urlencoded::from_str(href.split_once('?').unwrap().1).unwrap();
    assert_eq!(pairs, vec![("name".to_string(), name.to_string())]);
    site.fake.clear();
    site.get(&href.replacen("/ampi", "", 1)).await;
    assert_eq!(site.fake.requests()[0]["name"], name);

    // An op with every nasty character is a field name, and survives the form.
    let op = "gmail.a&b#c?d\"e f";
    let t = site.token().await;
    let body = serde_urlencoded::to_string([
        ("csrf", t.as_str()),
        ("scope", "chat"),
        (&format!("old.{op}"), "default"),
        (&format!("m.{op}"), "ask"),
    ])
    .unwrap();
    site.fake.clear();
    let c = Site::cookie();
    let r = site.post_raw("/set", &[("cookie", &c)], &body).await;
    assert_eq!(r.status, StatusCode::SEE_OTHER, "{}", r.body);
    assert_eq!(
        site.fake.requests()[0]["changes"],
        json!({ op: ["default", "ask"] })
    );
}

#[tokio::test]
async fn the_log_validates_before_and_keeps_scope_chat() {
    let site = Site::new(plain_daemon());
    site.get("/log?before=123").await;
    site.get("/log?before=12x").await;
    site.get("/log?before=1234567890123456").await;
    let seen = site.fake.requests();
    let acts: Vec<_> = seen.iter().filter(|r| r["cmd"] == "hub.activity").collect();
    assert_eq!(acts[0]["before"], json!(123));
    assert!(acts[1].get("before").is_none() && acts[2].get("before").is_none());
    assert!(
        acts.iter()
            .all(|r| r["scope"] == "chat" && r["session"] == SESSION)
    );
}

#[tokio::test]
async fn pulse_asks_exactly_hub_home() {
    let site = Site::new(plain_daemon());
    let r = site.get("/").await;
    assert_eq!(r.status, StatusCode::OK);
    assert_eq!(
        site.fake.requests(),
        vec![json!({"cmd": "hub.home", "session": SESSION, "scope": "chat"})]
    );
}

/// The real daemon sends `null` for empty database columns: an action's `items` (only email actions count
/// them), a watcher's `risk` and `description`. Pulse, the log and the watchers page must still render.
#[tokio::test]
async fn pages_read_the_nulls_the_daemon_sends() {
    let action = json!({"id": 9, "name": "w", "op": "gmail.label", "status": "done", "at": 1_765_115_000.0,
                        "items": null, "approval_id": null, "label": "Label", "args_summary": "", "result": "", "detail": []});
    let a = action.clone();
    let site = Site::new(
        move |req: &serde_json::Value| match req["cmd"].as_str().unwrap_or("") {
            "hub.home" => ok(
                json!({"pending": [], "stopped": false, "changes": "default", "watchers": [],
                               "today": {}, "recent": [a.clone()]}),
            ),
            "hub.activity" => {
                ok(json!({"watchers": [a.clone()], "chat": [], "changes": [], "pending": []}))
            }
            "hub.watchers" => ok(
                json!({"watchers": [{"scope": "watcher:p/w", "name": "w", "status": "active", "risk": null,
                                   "description": null, "last": null, "actions_today": 0}]}),
            ),
            _ => ok(json!({})),
        },
    );
    for path in ["/", "/log", "/flows"] {
        let r = site.get(path).await;
        assert_eq!(r.status, StatusCode::OK, "{path}: {}", r.body);
        assert!(!r.body.contains("didn't read right"), "{path}");
    }
    let r = site.get("/").await;
    assert!(r.body.contains("Label") && !r.body.contains("Label ×"));
}

#[tokio::test]
async fn pulse_has_ampis_verdict() {
    for (home, said) in [
        (
            json!({"pending": [], "watchers": []}),
            "All quiet. Nobody misbehaves.",
        ),
        (
            json!({"pending": [{"id": 1}], "watchers": [{"status": "failing"}]}),
            "2 things want a word. The rest behave.",
        ),
        (
            json!({"stopped": true}),
            "On hold. Watchers wait, chat still answers.",
        ),
        (
            json!({"changes": "off"}),
            "Changes are off. She reads, she doesn't touch.",
        ),
    ] {
        let site = Site::new(move |_| ok(home.clone()));
        let r = site.get("/").await;
        let h1 = r
            .doc()
            .select(&sel("h1"))
            .next()
            .unwrap()
            .text()
            .collect::<String>();
        assert_eq!(h1, said);
    }
}

#[tokio::test]
async fn done_notices_are_fixed_sentences() {
    let site = Site::new(plain_daemon());
    let r = site.get("/topics?done=asked&req=42").await;
    assert!(
        text_of(&r.doc()).contains("Request #42 waits for your Approve in Telegram (30 minutes).")
    );
    let r = site.get("/topics?done=asked&req=4x%3Cscript%3E").await;
    assert!(!text_of(&r.doc()).contains("4x"));
    let r = site.get("/topics?done=%3Cscript%3E").await;
    assert!(r.doc().select(&sel(".notice")).next().is_none());
    let r = site.get("/topics?done=stale").await;
    assert!(text_of(&r.doc()).contains("open too long"));
}

#[tokio::test]
async fn a_hostile_topic_scope_stays_text_everywhere() {
    let nasty = "topic:p/private/1\"><script>alert(1)</script>&x#y?z javascript:1";
    let base = daemon("t", "watcher:p/w1");
    let site = Site::new(move |req| match req["cmd"].as_str().unwrap_or("") {
        "hub.topics" => ok(
            json!({"topics": [{"scope": nasty, "title": nasty, "where": nasty,
            "role": nasty, "seen": null, "set": 0, "changes": "default", "off": [nasty],
            "watchers": [], "private": true, "waiting": {"role": nasty}}]}),
        ),
        "hub.role" | "hub.forget" | "hub.deliver" => err(nasty),
        _ => base(req),
    });
    let encoded = serde_urlencoded::to_string([("scope", nasty)]).unwrap();
    for path in [
        "/topics".to_string(),
        "/flows".to_string(),
        "/adapters".to_string(),
        format!("/adapters?{encoded}"),
    ] {
        let r = site.get(&path).await;
        assert_eq!(r.status, StatusCode::OK, "{path}");
        assert_clean(&path, &r);
        assert_headers(&path, &r);
        walk(&path, &r);
    }
    let r = site.get("/topics").await;
    assert!(text_of(&r.doc()).contains("<script>alert(1)</script>"));
    // The scope in a hidden field comes back to the daemon as it was.
    site.fake.clear();
    let asked = site.get(&format!("/adapters?{encoded}")).await;
    assert_eq!(site.fake.requests()[0]["scope"], nasty);
    assert!(
        asked
            .doc()
            .select(&sel("form[action='/ampi/set'] input[name=scope]"))
            .all(|e| e.value().attr("value") == Some(nasty))
    );
    // A refusal that quotes it is text too.
    for (path, fields) in [
        ("/role", vec![("scope", nasty), ("role", "x")]),
        ("/forget", vec![("scope", nasty)]),
        ("/deliver", vec![("scope", nasty), ("topic", nasty)]),
    ] {
        let r = site.post(path, &fields).await;
        assert_eq!(r.status, StatusCode::CONFLICT, "{path}");
        assert_clean(path, &r);
        assert_headers(path, &r);
        assert!(text_of(&r.doc()).contains("<script>alert(1)</script>"));
    }
}

#[tokio::test]
async fn replies_are_read_typed_within_the_caps() {
    let rows = |n: usize| (0..n).map(|_| json!({})).collect::<Vec<_>>();
    // At the list cap: read. One more: unreadable (a 502 page, no partial page).
    for (n, status) in [
        (ampi_dash::model::MAX_LIST, StatusCode::OK),
        (ampi_dash::model::MAX_LIST + 1, StatusCode::BAD_GATEWAY),
    ] {
        let site = Site::new(move |_| ok(json!({"recent": rows(n)})));
        let r = site.get("/").await;
        assert_eq!(r.status, status, "{n} rows");
        assert_clean("rows", &r);
        assert_headers("rows", &r);
    }
    // Over the byte cap: the same page, whatever the shape.
    let big = "x".repeat(ampi_dash::app::MAX_REPLY);
    let site = Site::new(move |_| ok(json!({"changes": big})));
    let r = site.get("/").await;
    assert_eq!(r.status, StatusCode::BAD_GATEWAY);
    assert!(text_of(&r.doc()).contains("can't read"));
    // A field of the wrong type, and a reply that is not an object at all.
    for reply in [
        ok(json!({"recent": "no"})),
        Reply::Json(json!([1, 2])),
        Reply::Json(json!("ok")),
    ] {
        let reply = std::sync::Mutex::new(Some(reply));
        let site = Site::new(move |_| {
            reply
                .lock()
                .unwrap()
                .take()
                .unwrap_or_else(|| ok(json!({})))
        });
        assert_eq!(site.get("/").await.status, StatusCode::BAD_GATEWAY);
    }
}
