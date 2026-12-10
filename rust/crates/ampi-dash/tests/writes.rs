#![cfg(target_os = "linux")]
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::type_complexity)]
//! POSTs: guard order, CSRF, field whitelists, the request each form makes, limits and refusals.

mod common;

use std::time::Duration;

use common::*;
use http::{Method, StatusCode};
use serde_json::{Value, json};

fn cmds_after(site: &Site) -> Vec<String> {
    site.fake.cmds()
}

#[tokio::test]
async fn sign_in_and_out() {
    let site = Site::new(plain_daemon());
    // the form never redeems
    let r = site.get_with(&format!("/login?k={KEY}"), &[]).await;
    assert_eq!(r.status, StatusCode::OK);
    assert!(site.fake.requests().is_empty());
    assert!(
        r.doc()
            .select(&sel("input[name=k]"))
            .next()
            .unwrap()
            .value()
            .attr("value")
            == Some(KEY)
    );

    let body = format!("k={KEY}");
    let r = site.post_raw("/login", &[], &body).await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);
    assert_eq!(r.location(), "/ampi/");
    assert_eq!(
        r.cookies(),
        vec![format!(
            "__Host-ampi={SESSION}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=43200"
        )]
    );
    assert_eq!(
        site.fake.requests(),
        vec![json!({"cmd": "web.login", "key": KEY})]
    );
    assert_headers("login", &r);

    // Origin is required and exact; no daemon call otherwise
    site.fake.clear();
    for origin in [
        "https://evil.test",
        "http://ampi.test",
        "null",
        "https://ampi.test:8443",
    ] {
        let r = site
            .send(
                Method::POST,
                "/login",
                &[
                    ("host", HOST),
                    ("origin", origin),
                    ("content-type", "application/x-www-form-urlencoded"),
                ],
                body.clone().into_bytes(),
            )
            .await;
        assert_eq!(r.status, StatusCode::FORBIDDEN, "{origin}");
        assert_headers("login origin", &r);
    }
    let r = site
        .send(
            Method::POST,
            "/login",
            &[
                ("host", HOST),
                ("content-type", "application/x-www-form-urlencoded"),
            ],
            body.clone().into_bytes(),
        )
        .await;
    assert_eq!(r.status, StatusCode::FORBIDDEN);
    assert!(site.fake.requests().is_empty());

    // a key of the wrong shape or extra fields never reach the daemon
    for bad in ["k=short", &format!("k={KEY}&x=1"), "", &format!("x={KEY}")] {
        let r = site.post_raw("/login", &[], bad).await;
        assert_eq!(r.status, StatusCode::UNAUTHORIZED, "{bad}");
        assert!(r.cookies().is_empty());
    }
    assert!(site.fake.requests().is_empty());

    // sign out: POST + CSRF, clears the cookie
    let r = site.post("/logout", &[]).await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);
    assert_eq!(
        r.cookies(),
        vec!["__Host-ampi=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0".to_string()]
    );
    assert_eq!(
        site.fake.requests(),
        vec![json!({"cmd": "web.logout", "session": SESSION})]
    );
}

#[tokio::test]
async fn a_refused_key_never_touches_the_cookie_and_down_is_503() {
    let site =
        Site::new(|_| err("this link was used or is too old: send /dashboard to Ampi again"));
    let c = Site::cookie();
    let r = site
        .post_raw("/login", &[("cookie", &c)], &format!("k={KEY}"))
        .await;
    assert_eq!(r.status, StatusCode::UNAUTHORIZED);
    assert!(r.cookies().is_empty());
    assert!(
        text_of(&r.doc())
            .contains("This link was used or is too old: send /dashboard to Ampi again.")
    );

    let site = Site::new(plain_daemon());
    site.fake.stop().await;
    let r = site.post_raw("/login", &[], &format!("k={KEY}")).await;
    assert_eq!(r.status, StatusCode::SERVICE_UNAVAILABLE);
    assert!(r.cookies().is_empty());
}

#[tokio::test]
async fn a_daemon_that_says_signed_out_clears_the_cookie_only_on_hub_calls() {
    let cleared = "__Host-ampi=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0".to_string();
    let site = Site::new(|r| {
        if r["cmd"] == "hub.home" {
            err("signed out: send /dashboard to Ampi")
        } else {
            ok(json!({}))
        }
    });
    let r = site.get("/").await;
    assert_eq!(r.status, StatusCode::UNAUTHORIZED);
    assert_eq!(r.cookies(), vec![cleared.clone()]);

    let site = Site::new(|r| {
        if r["cmd"] == "hub.stop" {
            err("signed out: send /dashboard to Ampi")
        } else {
            ok(json!({}))
        }
    });
    let r = site.post("/stop", &[]).await;
    assert_eq!(r.status, StatusCode::UNAUTHORIZED);
    assert_eq!(r.cookies(), vec![cleared.clone()]);

    // signing out when the daemon already forgot the session is still a clean sign-out
    let site = Site::new(|r| {
        if r["cmd"] == "web.logout" {
            err("signed out: send /dashboard to Ampi")
        } else {
            ok(json!({}))
        }
    });
    let r = site.post("/logout", &[]).await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);
    assert_eq!(r.cookies(), vec![cleared]);
}
#[tokio::test]
async fn csrf_is_checked_before_any_daemon_call_and_stale_goes_back_to_the_page() {
    let site = Site::new(plain_daemon());
    let c = Site::cookie();
    for (path, back) in [
        ("/stop", "/ampi/?done=stale"),
        ("/pause", "/ampi/flows?done=stale"),
        ("/role", "/ampi/topics?done=stale"),
        ("/revoke", "/ampi/given?done=stale"),
        ("/infosave", "/ampi/info?done=stale"),
        ("/infodelete", "/ampi/info?done=stale"),
        ("/phoneset", "/ampi/phone?done=stale"),
    ] {
        for body in ["csrf=wrong", "", "csrf="] {
            let r = site.post_raw(path, &[("cookie", &c)], body).await;
            assert_eq!(r.status, StatusCode::SEE_OTHER, "{path} {body}");
            assert_eq!(r.location(), back);
            assert_headers(path, &r);
        }
    }
    let r = site
        .post_raw(
            "/set",
            &[("cookie", &c)],
            "csrf=wrong&scope=watcher%3Ap%2Fw1",
        )
        .await;
    assert_eq!(
        r.location(),
        "/ampi/adapters?scope=watcher%3Ap%2Fw1&done=stale"
    );
    assert!(site.fake.requests().is_empty());
    // no cookie at all: signed out, nothing asked
    let r = site.post_raw("/stop", &[], "csrf=x").await;
    assert_eq!(r.status, StatusCode::UNAUTHORIZED);
    assert!(site.fake.requests().is_empty());
}

#[tokio::test]
async fn each_write_makes_exactly_dash_pys_request() {
    let site = Site::new(plain_daemon());
    let s = SESSION;
    let cases: Vec<(&str, Vec<(&str, &str)>, Value, &str)> = vec![
        (
            "/stop",
            vec![],
            json!({"cmd": "hub.stop", "session": s}),
            "/ampi/?done=stopped",
        ),
        (
            "/resume",
            vec![],
            json!({"cmd": "hub.resume", "session": s, "scopes": [], "everything": true}),
            "/ampi/?done=resumed",
        ),
        (
            "/resume",
            vec![("scope", "watcher:p/w1")],
            json!({"cmd": "hub.resume", "session": s, "scopes": ["watcher:p/w1"], "everything": false}),
            "/ampi/flows?done=resumed",
        ),
        (
            "/pause",
            vec![("scope", "watcher:p/w1")],
            json!({"cmd": "hub.pause", "session": s, "scopes": ["watcher:p/w1"]}),
            "/ampi/flows?done=paused",
        ),
        (
            "/deliver",
            vec![("scope", "watcher:p/w1"), ("topic", "")],
            json!({"cmd": "hub.deliver", "session": s, "scope": "watcher:p/w1", "topic": ""}),
            "/ampi/flows?done=moved",
        ),
        (
            "/deliver",
            vec![("scope", "watcher:p/w1"), ("topic", "topic:p/private/12")],
            json!({"cmd": "hub.deliver", "session": s, "scope": "watcher:p/w1", "topic": "topic:p/private/12"}),
            "/ampi/flows?done=moved",
        ),
        (
            "/role",
            vec![("scope", "topic:p/private/12"), ("role", "a\r\nb")],
            json!({"cmd": "hub.role", "session": s, "scope": "topic:p/private/12", "role": "a\nb"}),
            "/ampi/topics?done=saved",
        ),
        (
            "/forget",
            vec![("scope", "topic:p/private/12")],
            json!({"cmd": "hub.forget", "session": s, "scope": "topic:p/private/12"}),
            "/ampi/topics?done=forgotten",
        ),
        (
            "/revoke",
            vec![("kind", "telegram"), ("key", "[-1001234567890,\"send\"]")],
            json!({"cmd": "hub.revoke", "session": s, "kind": "telegram", "key": [-1_001_234_567_890_i64, "send"]}),
            "/ampi/given?done=removed",
        ),
        (
            "/revoke",
            vec![("kind", "watcher"), ("key", "[5]")],
            json!({"cmd": "hub.revoke", "session": s, "kind": "watcher", "key": [5]}),
            "/ampi/given?done=removed",
        ),
    ];
    for (path, fields, want, to) in cases {
        site.fake.clear();
        let r = site.post(path, &fields).await;
        assert_eq!(r.status, StatusCode::SEE_OTHER, "{path} {}", r.body);
        assert_eq!(r.location(), to, "{path}");
        assert!(r.cookies().is_empty());
        assert_eq!(site.fake.requests(), vec![want], "{path}");
    }
}

#[tokio::test]
async fn a_request_is_read_in_full_and_answered() {
    let site = Site::new(plain_daemon());
    let r = site.get("/request?id=130").await;
    assert_eq!(
        site.fake.requests(),
        vec![json!({"cmd": "hub.request", "session": SESSION, "scope": "chat", "id": 130})]
    );
    let doc = r.doc();
    let forms: Vec<Vec<(String, String)>> = doc
        .select(&sel("form[action='/ampi/decide']"))
        .map(|f| {
            f.select(&sel("input"))
                .map(|i| i.value())
                .filter(|i| i.attr("name") != Some("csrf"))
                .map(|i| {
                    (
                        i.attr("name").unwrap().to_string(),
                        i.attr("value").unwrap().to_string(),
                    )
                })
                .collect()
        })
        .collect();
    let pair = |k: &str, v: &str| (k.to_string(), v.to_string());
    assert_eq!(
        forms,
        vec![
            vec![pair("id", "130"), pair("choice", "all"), pair("sure", "1")],
            vec![pair("id", "130"), pair("choice", "ask")],
            vec![pair("id", "130"), pair("choice", "reject")],
        ]
    );
    // only the high-risk one hides behind a first press
    assert_eq!(
        doc.select(&sel("details.twice form[action='/ampi/decide']"))
            .count(),
        1
    );

    for (fields, confirmed) in [
        (vec![("id", "130"), ("choice", "all"), ("sure", "1")], true),
        (vec![("id", "130"), ("choice", "ask")], false),
    ] {
        site.fake.clear();
        let r = site.post("/decide", &fields).await;
        assert_eq!(r.location(), "/ampi/request?id=130&done=answered");
        assert_eq!(
            site.fake.requests(),
            vec![
                json!({"cmd": "hub.decide", "session": SESSION, "id": 130, "choice": fields[1].1, "confirmed": confirmed})
            ]
        );
    }
    site.fake.clear();
    for bad in [
        vec![("id", "x"), ("choice", "ask")],
        vec![("id", "130"), ("choice", "ask"), ("nonce", "1")],
    ] {
        let r = site.post("/decide", &bad).await;
        assert_eq!(r.status, StatusCode::BAD_REQUEST);
    }
    assert!(site.fake.requests().is_empty());
    assert_eq!(
        site.get("/request?id=x").await.status,
        StatusCode::NOT_FOUND
    );

    for status in ["working", "confirming"] {
        let site = Site::new(move |_| ok(json!({"status": status, "text": "t"})));
        let r = site
            .post("/decide", &[("id", "5"), ("choice", "approve")])
            .await;
        assert_eq!(r.location(), format!("/ampi/request?id=5&done={status}"));
    }
}

#[tokio::test]
async fn personal_info_is_shown_saved_and_deleted() {
    let site = Site::new(plain_daemon());
    let r = site.get("/info?e=card-main").await;
    let doc = r.doc();
    assert_eq!(doc.select(&sel("details.card[open]")).count(), 1);
    // a stored card's number is a hint, never a value that would be sent back
    let number = doc.select(&sel("input[name='f.number']")).next().unwrap();
    assert_eq!(number.value().attr("value"), Some(""));
    assert_eq!(number.value().attr("placeholder"), Some("Visa •••• 4242"));
    let city = doc.select(&sel("input[name='f.city']")).next().unwrap();
    assert_eq!(city.value().attr("value"), Some("Quiet text"));
    assert_eq!(
        doc.select(&sel("input[name=name]"))
            .next()
            .unwrap()
            .value()
            .attr("pattern"),
        Some(r"[a-z][a-z0-9\-]*")
    );
    // an entry's switches are drawn as stored; the default card has none
    assert_eq!(doc.select(&sel("input[name=search][checked]")).count(), 1);
    assert_eq!(
        doc.select(&sel("input[name=revealable][checked]")).count(),
        2
    );
    assert_eq!(doc.select(&sel("input[name=default]")).count(), 0);
    let new = site.get("/info?add=card").await.doc();
    assert_eq!(new.select(&sel("input[name=default]")).count(), 1);

    site.fake.clear();
    let r = site
        .post(
            "/infosave",
            &[
                ("entry", "home"),
                ("kind", "place"),
                ("rev", "r2"),
                ("name", "home"),
                ("f.line1", "A & B 1"),
                ("f.city", "Ä"),
                ("search", "1"),
            ],
        )
        .await;
    assert_eq!(r.location(), "/ampi/info?e=home&done=saved");
    assert_eq!(
        site.fake.requests(),
        vec![
            json!({"cmd": "hub.infosave", "session": SESSION, "entry": "home", "kind": "place", "rev": "r2", "name": "home",
            "fields": {"line1": "A & B 1", "city": "Ä"}, "search": true, "revealable": false, "default": false})
        ]
    );
    site.fake.clear();
    let r = site
        .post("/infodelete", &[("entry", "gym"), ("rev", "r9")])
        .await;
    assert_eq!(r.location(), "/ampi/info?done=removed");
    assert_eq!(
        site.fake.requests(),
        vec![json!({"cmd": "hub.infodelete", "session": SESSION, "entry": "gym", "rev": "r9"})]
    );
    site.fake.clear();
    let r = site
        .post("/infosave", &[("kind", "note"), ("number", "1")])
        .await;
    assert_eq!(r.status, StatusCode::BAD_REQUEST);
    assert!(site.fake.requests().is_empty());

    for (reply, done) in [
        (json!({"changed": 0, "entry": "gym"}), "same"),
        (json!({"changed": 1, "entry": "gym", "lost": true}), "lost"),
    ] {
        let site = Site::new(move |_| ok(reply.clone()));
        let r = site.post("/infosave", &[("name", "gym")]).await;
        assert_eq!(r.location(), format!("/ampi/info?e=gym&done={done}"));
    }
}

#[tokio::test]
async fn an_approval_is_reported_as_asked_with_a_digits_only_id() {
    let site = Site::new(|_| ok(json!({"changed": 0, "approval": 31})));
    let r = site
        .post("/role", &[("scope", "topic:p/private/12"), ("role", "x")])
        .await;
    assert_eq!(r.location(), "/ampi/topics?done=asked&req=31");
    let site = Site::new(|_| ok(json!({"changed": 2, "approval": 32})));
    let r = site
        .post(
            "/set",
            &[
                ("scope", "chat"),
                ("old.gmail.send", "ask"),
                ("m.gmail.send", "off"),
            ],
        )
        .await;
    assert_eq!(r.location(), "/ampi/adapters?scope=chat&done=both&req=32");
    let site = Site::new(|_| ok(json!({"changed": 0, "approval": -5})));
    let r = site
        .post("/role", &[("scope", "topic:p/private/12"), ("role", "x")])
        .await;
    assert_eq!(r.location(), "/ampi/topics?done=saved");
}

#[tokio::test]
async fn a_daemon_error_on_a_write_is_409_and_keeps_the_session() {
    let site = Site::new(|r| {
        if r["cmd"] == "hub.home" {
            ok(json!({}))
        } else {
            err("that was <b>already</b> done")
        }
    });
    let r = site.post("/stop", &[]).await;
    assert_eq!(r.status, StatusCode::CONFLICT);
    assert!(r.cookies().is_empty());
    assert!(text_of(&r.doc()).contains("that was <b>already</b> done"));
    assert!(r.doc().select(&sel("main p b")).next().is_none());
    assert_clean("409", &r);
    assert_headers("409", &r);
}

#[tokio::test]
async fn a_post_is_never_retried_after_a_timeout() {
    let site = Site::with(
        |r| {
            if r["cmd"] == "hub.stop" {
                Reply::Late(Duration::from_millis(600), json!({"ok": true}))
            } else {
                ok(json!({}))
            }
        },
        |a| a.with_timeouts(Duration::from_millis(150)),
    );
    site.token().await;
    let r = site.post("/stop", &[]).await;
    assert_eq!(r.status, StatusCode::GATEWAY_TIMEOUT);
    assert!(text_of(&r.doc()).contains("may or may not have happened"));
    tokio::time::sleep(Duration::from_millis(800)).await;
    assert_eq!(cmds_after(&site), vec!["hub.stop"]);
}

fn adapter_body(token: &str, changed: usize, total: usize, extra: &[(&str, &str)]) -> String {
    let mut pairs: Vec<(String, String)> = vec![
        ("csrf".into(), token.into()),
        ("scope".into(), "chat".into()),
        ("adapter".into(), "gmail".into()),
    ];
    for i in 0..total {
        let op = format!("gmail.op{i:03}");
        pairs.push((format!("old.{op}"), "default".into()));
        pairs.push((
            format!("m.{op}"),
            if i < changed { "ask" } else { "default" }.into(),
        ));
    }
    pairs.extend(
        extra
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string())),
    );
    serde_urlencoded::to_string(&pairs).unwrap()
}

#[tokio::test]
async fn the_adapters_form_takes_60_changes_and_refuses_61_duplicates_and_strangers() {
    let site = Site::new(plain_daemon());
    let t = site.token().await;
    let c = Site::cookie();

    let body = adapter_body(&t, 60, 90, &[]);
    assert!(body.len() < 16 * 1024, "{} bytes", body.len());
    let r = site.post_raw("/set", &[("cookie", &c)], &body).await;
    assert_eq!(r.status, StatusCode::SEE_OTHER, "{}", r.body);
    let asked = site.fake.requests();
    assert_eq!(asked.len(), 1);
    assert_eq!(asked[0]["cmd"], "hub.set");
    assert_eq!(asked[0]["changes"].as_object().unwrap().len(), 60);
    assert_eq!(
        asked[0]["changes"]["gmail.op000"],
        json!(["default", "ask"])
    );

    site.fake.clear();
    let r = site
        .post_raw("/set", &[("cookie", &c)], &adapter_body(&t, 61, 90, &[]))
        .await;
    assert_eq!(r.status, StatusCode::BAD_REQUEST);
    assert_headers("61", &r);
    assert_clean("61", &r);

    for (what, body) in [
        (
            "400 duplicate m.",
            adapter_body(&t, 1, 3, &[("m.gmail.op000", "off")]),
        ),
        (
            "400 duplicate scope",
            adapter_body(&t, 1, 3, &[("scope", "chat")]),
        ),
        (
            "400 stranger",
            adapter_body(&t, 1, 3, &[("everything", "true")]),
        ),
        (
            "400 bad mode",
            adapter_body(&t, 1, 3, &[("old.x", "default"), ("m.x", "full")]),
        ),
        ("400 no old", adapter_body(&t, 1, 3, &[("m.zzz", "ask")])),
    ] {
        let r = site.post_raw("/set", &[("cookie", &c)], &body).await;
        assert_eq!(r.status, StatusCode::BAD_REQUEST, "{what}");
        assert_headers(what, &r);
        assert_clean(what, &r);
    }
    assert!(
        site.fake.requests().is_empty(),
        "nothing refused reached the daemon"
    );

    // nothing changed: no daemon call, a gentle answer
    let r = site
        .post_raw("/set", &[("cookie", &c)], &adapter_body(&t, 0, 5, &[]))
        .await;
    assert_eq!(r.location(), "/ampi/adapters?scope=chat&done=same");
    assert!(site.fake.requests().is_empty());
}

#[tokio::test]
async fn the_largest_scope_renders_and_posts_back_within_the_body_cap() {
    // 200 ops in one adapter: the page lists them all, and a form with 60 changes of them fits in 16 KB.
    let site = Site::new(|r| {
        if r["cmd"] == "hub.abilities" {
            ok(
                json!({"scope": "chat", "changes": "default", "waiting": {}, "adapters": [{"adapter": "gmail", "name": "Gmail", "mode": "default", "modes": ["off", "ask", "default"], "ops": ops(200, "gmail"), "never": []}]}),
            )
        } else {
            ok(json!({"changed": 0, "approval": null}))
        }
    });
    let r = site.get("/adapters").await;
    assert_eq!(r.status, StatusCode::OK);
    assert_clean("big", &r);
    assert_eq!(
        r.doc()
            .select(&sel(
                "form[action='/ampi/set'] input[type=radio][value=ask]"
            ))
            .count(),
        202
    );
    let t = site.token().await;
    let body = adapter_body(&t, 60, 200, &[]);
    assert!(body.len() < 16 * 1024, "{} bytes", body.len());
    let c = Site::cookie();
    assert_eq!(
        site.post_raw("/set", &[("cookie", &c)], &body).await.status,
        StatusCode::SEE_OTHER
    );
}

#[tokio::test]
async fn revoke_keys_are_typed() {
    let site = Site::new(plain_daemon());
    for key in [
        "[true]",
        "[1.5]",
        "[[1]]",
        "[]",
        "[1,2,3]",
        "{\"a\":1}",
        "nonsense",
        "[null]",
        "[\"a\",{}]",
        "",
    ] {
        let r = site
            .post("/revoke", &[("kind", "telegram"), ("key", key)])
            .await;
        assert_eq!(r.status, StatusCode::UNPROCESSABLE_ENTITY, "{key}");
    }
    let r = site
        .post("/revoke", &[("kind", "everything"), ("key", "[1]")])
        .await;
    assert_eq!(r.status, StatusCode::UNPROCESSABLE_ENTITY);
    assert!(site.fake.requests().is_empty());
    // the key on the page round-trips exactly (integers stay integers)
    let page = site.get("/given").await;
    let keys: Vec<String> = page
        .doc()
        .select(&sel("input[name=key]"))
        .filter_map(|e| e.value().attr("value").map(String::from))
        .collect();
    assert_eq!(
        keys[0],
        format!(
            "[-1001234567890,{}]",
            serde_json::to_string("Quiet text").unwrap()
        )
    );
    assert_eq!(keys[2], "[5]");
}

#[tokio::test]
async fn phone_changes_and_another_app() {
    let site = Site::new(plain_daemon());
    // rows
    let r = site
        .post(
            "/phoneset",
            &[
                ("old.*", "ask"),
                ("m.*", "full"),
                ("old.com.a.b", "read"),
                ("m.com.a.b", "read"),
            ],
        )
        .await;
    assert_eq!(r.status, StatusCode::SEE_OTHER, "{}", r.body);
    assert_eq!(
        site.fake.requests().last().unwrap()["changes"],
        json!({"*": ["ask", "full"]})
    );
    assert_eq!(site.fake.requests().last().unwrap()["cmd"], "hub.phoneset");
    // another app: the handler learns its mode now first
    site.fake.clear();
    let r = site
        .post(
            "/phoneset",
            &[("app", "com.wolt.android"), ("mode", "read")],
        )
        .await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);
    assert_eq!(site.fake.cmds(), vec!["hub.phone", "hub.phoneset"]);
    assert_eq!(
        site.fake.requests()[1]["changes"],
        json!({"com.wolt.android": ["ask", "read"]})
    );
    // an app already at that mode: nothing to do
    site.fake.clear();
    let r = site
        .post("/phoneset", &[("app", "com.a.b"), ("mode", "read")])
        .await;
    assert_eq!(r.location(), "/ampi/phone?done=same");
    assert_eq!(site.fake.cmds(), vec!["hub.phone"]);
    // not a package, not a mode, both shapes at once
    site.fake.clear();
    for fields in [
        vec![("app", "nope"), ("mode", "read")],
        vec![("app", "com.a.b"), ("mode", "default")],
        vec![("app", "com.a.b"), ("mode", "read"), ("old.*", "ask")],
    ] {
        let r = site.post("/phoneset", &fields).await;
        assert!(
            matches!(
                r.status,
                StatusCode::UNPROCESSABLE_ENTITY | StatusCode::BAD_REQUEST
            ),
            "{fields:?}"
        );
    }
    assert!(site.fake.requests().is_empty());
}

#[tokio::test]
async fn bodies_and_methods_are_checked_and_every_refusal_carries_the_headers() {
    let site = Site::new(plain_daemon());
    let c = Site::cookie();
    let t = site.token().await;
    let len = |b: &str| b.len().to_string();

    let big = format!("csrf={t}&role={}", "x".repeat(17 * 1024));
    let r = site.post_raw("/role", &[("cookie", &c)], &big).await;
    assert_eq!(r.status, StatusCode::PAYLOAD_TOO_LARGE);
    assert_headers("413", &r);
    assert_clean("413", &r);
    // the same without a declared length (chunked): the reader's cap
    let r = site
        .send(
            Method::POST,
            "/role",
            &[
                ("host", HOST),
                ("origin", URL),
                ("cookie", &c),
                ("content-type", "application/x-www-form-urlencoded"),
            ],
            big.clone().into_bytes(),
        )
        .await;
    assert_eq!(r.status, StatusCode::PAYLOAD_TOO_LARGE);

    for ctype in [
        "application/json",
        "text/plain",
        "multipart/form-data; boundary=x",
        "",
    ] {
        let body = format!("csrf={t}");
        let l = len(&body);
        let r = site
            .send(
                Method::POST,
                "/stop",
                &[
                    ("host", HOST),
                    ("origin", URL),
                    ("cookie", &c),
                    ("content-type", ctype),
                    ("content-length", &l),
                ],
                body.into_bytes(),
            )
            .await;
        assert_eq!(r.status, StatusCode::UNSUPPORTED_MEDIA_TYPE, "{ctype:?}");
        assert_headers("415", &r);
        assert_clean("415", &r);
    }
    // a charset parameter is fine
    let body = format!("csrf={t}");
    let r = site
        .post_raw(
            "/stop",
            &[
                ("cookie", &c),
                (
                    "content-type",
                    "application/x-www-form-urlencoded; charset=UTF-8",
                ),
            ],
            &body,
        )
        .await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);

    let r = site
        .post("/revoke", &[("kind", "site"), ("key", "nonsense")])
        .await;
    assert_eq!(r.status, StatusCode::UNPROCESSABLE_ENTITY);
    assert_headers("422", &r);
    assert_clean("422", &r);

    let r = site.get_with("/stop", &[("cookie", &c)]).await;
    assert_eq!(r.status, StatusCode::METHOD_NOT_ALLOWED);
    assert_headers("405", &r);
    assert_clean("405", &r);
    let r = site
        .send(
            Method::DELETE,
            "/",
            &[("host", HOST), ("origin", URL), ("cookie", &c)],
            vec![],
        )
        .await;
    assert_eq!(r.status, StatusCode::METHOD_NOT_ALLOWED);
    assert_headers("405 delete", &r);
    assert_clean("405 delete", &r);
    let r = site
        .send(
            Method::PUT,
            "/stop",
            &[("host", HOST), ("origin", URL), ("cookie", &c)],
            vec![],
        )
        .await;
    assert!(matches!(r.status, StatusCode::METHOD_NOT_ALLOWED));
    assert_headers("405 put", &r);
    assert_clean("405 put", &r);
    let r = site.get("/no/such").await;
    assert_eq!(r.status, StatusCode::NOT_FOUND);
    assert_headers("404", &r);
    let r = site.get("/ampi.css").await;
    assert_eq!(r.status, StatusCode::OK);
    assert_headers("css", &r);
    assert!(r.header("content-type").starts_with("text/css"));
    assert!(
        !r.body.contains("@import") && !r.body.contains("url("),
        "the stylesheet loads nothing"
    );
}

#[tokio::test]
async fn host_origin_and_sec_fetch_site_are_the_guards() {
    let site = Site::new(plain_daemon());
    let c = Site::cookie();
    for host in ["evil.test", "ampi.test.evil.test", "AMPI.TEST", "127.0.0.1"] {
        let r = site.get_with("/", &[("host", host), ("cookie", &c)]).await;
        assert_eq!(r.status, StatusCode::MISDIRECTED_REQUEST, "{host}");
        assert_headers(host, &r);
    }
    assert!(site.fake.requests().is_empty());
    let t = site.token().await;
    let body = format!("csrf={t}");
    for origin in [
        "https://evil.test",
        "http://ampi.test",
        "https://ampi.test.evil.test",
        "https://ampi.test:8443",
        "null",
    ] {
        let l = body.len().to_string();
        let r = site
            .send(
                Method::POST,
                "/stop",
                &[
                    ("host", HOST),
                    ("origin", origin),
                    ("cookie", &c),
                    ("content-type", "application/x-www-form-urlencoded"),
                    ("content-length", &l),
                ],
                body.clone().into_bytes(),
            )
            .await;
        assert_eq!(r.status, StatusCode::FORBIDDEN, "{origin}");
    }
    let r = site
        .post_raw(
            "/stop",
            &[("cookie", &c), ("sec-fetch-site", "cross-site")],
            &body,
        )
        .await;
    assert_eq!(r.status, StatusCode::FORBIDDEN);
    let r = site
        .post_raw(
            "/stop",
            &[("cookie", &c), ("sec-fetch-site", "same-origin")],
            &body,
        )
        .await;
    assert_eq!(r.status, StatusCode::SEE_OTHER);
    assert_eq!(site.fake.cmds(), vec!["hub.stop"]);
}

#[tokio::test]
async fn bad_cookies_are_signed_out_without_a_daemon_call() {
    let site = Site::new(plain_daemon());
    let short = format!("__Host-ampi={}", "x".repeat(42));
    let long = format!("__Host-ampi={}", "x".repeat(44));
    let odd = format!("__Host-ampi={}", "?".repeat(43));
    let twice = format!("{}; {}", Site::cookie(), Site::cookie());
    for cookie in [
        short,
        long,
        odd,
        twice,
        "__Host-ampi=".to_string(),
        format!("other={SESSION}"),
    ] {
        let r = site.get_with("/", &[("cookie", &cookie)]).await;
        assert_eq!(r.status, StatusCode::UNAUTHORIZED, "{cookie}");
        assert!(r.cookies().is_empty());
    }
    assert!(site.fake.requests().is_empty());
}

/// A plain daemon whose every answer comes after `d`.
fn slow(d: Duration) -> impl Fn(&Value) -> Reply + Send + Sync + 'static {
    let base = plain_daemon();
    move |req: &Value| match base(req) {
        Reply::Json(v) => Reply::Late(d, v),
        other => other,
    }
}

#[tokio::test]
async fn the_asks_of_one_request_share_one_budget() {
    // Each answer comes in time; two of them together do not.
    let site = Site::with(slow(Duration::from_millis(300)), |a| {
        a.with_budget(Duration::from_millis(500))
    });
    let r = site.get("/log").await;
    assert_eq!(r.status, StatusCode::SERVICE_UNAVAILABLE, "a read");
    assert!(text_of(&r.doc()).contains("didn't answer in time"));
    assert_eq!(site.fake.cmds(), vec!["hub.activity", "hub.watchers"]);

    // A write whose first ask (the read of the phone's modes) used most of the time: the change may have happened.
    site.fake.clear();
    let t = site.token().await;
    let body = serde_urlencoded::to_string([
        ("csrf", t.as_str()),
        ("app", "com.wolt.android"),
        ("mode", "read"),
    ])
    .unwrap();
    let c = Site::cookie();
    let r = site.post_raw("/phoneset", &[("cookie", &c)], &body).await;
    assert_eq!(r.status, StatusCode::GATEWAY_TIMEOUT);
    assert!(text_of(&r.doc()).contains("may or may not have happened"));
    assert_clean("budget", &r);
    assert_headers("budget", &r);
}

#[tokio::test]
async fn the_read_before_a_phone_write_has_the_reads_error_mapping() {
    let site = Site::with(
        |r| {
            if r["cmd"] == "hub.phone" {
                Reply::Late(Duration::from_millis(600), json!({"ok": true}))
            } else {
                ok(json!({}))
            }
        },
        |a| a.with_timeouts(Duration::from_millis(150)),
    );
    let r = site
        .post(
            "/phoneset",
            &[("app", "com.wolt.android"), ("mode", "read")],
        )
        .await;
    assert_eq!(r.status, StatusCode::SERVICE_UNAVAILABLE);
    assert!(!text_of(&r.doc()).contains("may or may not"));
}

#[tokio::test]
async fn a_login_that_got_no_answer_says_the_link_may_have_been_used() {
    let site = Site::with(
        |r| {
            if r["cmd"] == "web.login" {
                Reply::Late(Duration::from_millis(600), json!({"ok": true}))
            } else {
                ok(json!({}))
            }
        },
        |a| a.with_timeouts(Duration::from_millis(150)),
    );
    let body = serde_urlencoded::to_string([("k", KEY)]).unwrap();
    let r = site.post_raw("/login", &[], &body).await;
    assert_eq!(r.status, StatusCode::SERVICE_UNAVAILABLE);
    let text = text_of(&r.doc());
    assert!(text.contains("may have been used"), "{text}");
    assert!(text.contains("/dashboard"), "{text}");
    assert!(!text.contains("isn't reachable"), "{text}");
    assert!(r.cookies().is_empty());
}

#[tokio::test]
async fn op_ids_up_to_the_daemons_longest_are_taken() {
    // The longest op id the daemon knows is a phone app's package name: 549 characters.
    let site = Site::new(plain_daemon());
    let t = site.token().await;
    let c = Site::cookie();
    for (len, status) in [
        (ampi_dash::app::MAX_OP_ID, StatusCode::SEE_OTHER),
        (ampi_dash::app::MAX_OP_ID + 1, StatusCode::BAD_REQUEST),
    ] {
        let op = "a".repeat(len);
        let body = serde_urlencoded::to_string([
            ("csrf", t.as_str()),
            ("scope", "chat"),
            (&format!("old.{op}"), "default"),
            (&format!("m.{op}"), "ask"),
        ])
        .unwrap();
        let r = site.post_raw("/set", &[("cookie", &c)], &body).await;
        assert_eq!(r.status, status, "{len}");
    }
}
