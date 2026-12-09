//! `/persona`, `/topic`, `/info`, `/dashboard`, a topic's role and limits in a run, and the `pi:` buttons, against a
//! fake ampi-tools socket.

use std::path::Path;
use std::sync::Mutex;

use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;

use super::*;

pub(super) type Seen = Arc<Mutex<Vec<Value>>>;

/// A fake ampi-tools: answers each request with `reply(request)` and records it.
pub(super) fn fake_tools(
    sock: &Path,
    reply: impl Fn(&Value) -> Value + Send + Sync + 'static,
) -> Seen {
    let seen: Seen = Arc::new(Mutex::new(Vec::new()));
    let listener = UnixListener::bind(sock).unwrap_or_else(|e| panic!("{e}"));
    let log = Arc::clone(&seen);
    let reply = Arc::new(reply);
    tokio::spawn(async move {
        loop {
            let Ok((stream, _)) = listener.accept().await else {
                return;
            };
            let (log, reply) = (Arc::clone(&log), Arc::clone(&reply));
            tokio::spawn(async move {
                let mut stream = BufReader::new(stream);
                let mut line = String::new();
                if stream.read_line(&mut line).await.unwrap_or(0) == 0 {
                    return;
                }
                let req: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
                let out = reply(&req);
                log.lock().unwrap_or_else(PoisonError::into_inner).push(req);
                let _ = stream.get_mut().write_all(out.to_string().as_bytes()).await;
                let _ = stream.get_mut().shutdown().await;
            });
        }
    });
    seen
}

pub(super) fn requests(seen: &Seen) -> Vec<Value> {
    seen.lock().unwrap_or_else(PoisonError::into_inner).clone()
}

/// A rig whose bot uses a fake tools socket.
fn rig_tools(script: &str, reply: impl Fn(&Value) -> Value + Send + Sync + 'static) -> (Rig, Seen) {
    let r = rig(script, false, 0.0);
    let sock = r.dir.join("tools.sock");
    let seen = fake_tools(&sock, reply);
    r.bot.wire(Extras {
        tg_socket: None,
        tools: Some(ToolsUse::new(&sock)),
        ..Extras::default()
    });
    (r, seen)
}

fn topic_reply(req: &Value) -> Value {
    let _ = req;
    json!({"ok": true, "role": "Be brief.", "off": ["web"], "restricted": true, "limited": true,
           "settings": {"web.*": "off"}, "chat": {}, "watchers": []})
}

#[tokio::test]
async fn persona_is_set_shown_and_ended_by_the_owner_only() {
    let r = rig(OK_REPLY, false, 0.0);
    say(&r, OWNER, 0, 1, "/persona").await;
    say(&r, OWNER, 0, 2, "/persona butler").await;
    say(
        &r,
        OWNER,
        0,
        3,
        "/persona   Talk\u{200b} like\u{202e} a pirate \n\n  ",
    )
    .await;
    say(&r, OWNER, 0, 4, &format!("/persona {}", "x".repeat(1501))).await;
    say(&r, OWNER, 0, 5, "/persona OFF").await;
    let got = texts(&r, &owner(), 5, 5).await;
    assert!(
        got[0].starts_with(
            "Persona: default\n\nReady-made ones:\n/persona concise – Short and plain."
        )
    );
    assert!(got[0].ends_with("from the next message on."));
    assert_eq!(
        got[1],
        "From the next message on: butler.\n“A discreet, impeccably polite butler with dry British wit. Formal address, calm, never gushing, always brief.”\n/persona off – back to the default."
    );
    assert_eq!(
        got[2],
        "From the next message on: your own words.\n“Talk like a pirate”\n/persona off – back to the default."
    );
    assert_eq!(
        got[3],
        "That's 1501 characters; at most 1500 fit. Nothing changed."
    );
    assert_eq!(got[4], "Back to my default tone.");
    assert_eq!(
        r.bot.store.get_setting("main", persona::KEY).ok().flatten(),
        None
    );
    // in a group: only the private chat
    let g = ConvKey::from_native(GROUP, 0);
    say(&r, GROUP, 0, 6, "/persona butler").await;
    assert_eq!(
        texts(&r, &g, 1, 5).await,
        vec!["My persona is set in the private chat."]
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn topic_commands_ask_the_tools_service_and_say_what_holds() {
    let (r, seen) = rig_tools(OK_REPLY, topic_reply);
    let t = ConvKey::from_native(OWNER, 7);
    let cases: [(&str, Value); 7] = [
        (
            "/topic role You are\nan accountant",
            json!({"role": "You are\nan accountant"}),
        ),
        ("/topic\nrole X", json!({"role": "X"})),
        ("/topic role Clear", json!({"role": ""})),
        ("/topic ask gmail", json!({"changes": {"gmail.*": "ask"}})),
        (
            "/topic changes on",
            json!({"changes": {"changes.*": "default"}}),
        ),
        ("/topic on web", json!({"changes": {"web.*": "default"}})),
        ("/topic reset", json!({"reset": true})),
    ];
    for (i, (text, _)) in cases.iter().enumerate() {
        say(&r, OWNER, 7, 10 + i as i64, text).await;
    }
    let got = texts(&r, &t, cases.len(), 10).await;
    assert_eq!(got.len(), cases.len());
    assert_eq!(
        got[0],
        "Role: Be brief.\nHere: web: off\nIt holds from your next message here."
    );
    let asked = requests(&seen);
    for (req, (_, extra)) in asked.iter().zip(cases.iter()) {
        let mut want = json!({"cmd": "topic.set", "scope": "topic:main/private/7"});
        for (k, v) in extra.as_object().into_iter().flatten() {
            want[k] = v.clone();
        }
        assert!(
            asked.iter().any(|a| a == &want),
            "{req} not in {asked:?}: wanted {want}"
        );
    }
    // a bare /topic reads and adds the help; nonsense asks nothing
    say(&r, OWNER, 7, 30, "/topic").await;
    say(&r, OWNER, 7, 31, "/topic nonsense").await;
    let got = texts(&r, &t, cases.len() + 2, 10).await;
    // (the two answers may come in either order)
    let tail = &got[cases.len()..];
    assert!(
        tail.iter()
            .any(|g| g.starts_with("Role: Be brief.\nHere: web: off\n\n/topic role TEXT")),
        "{got:?}"
    );
    assert!(tail.iter().any(|g| g.starts_with("/topic role TEXT")));
    assert_eq!(
        requests(&seen).last().cloned().unwrap_or_default(),
        json!({"cmd": "topic.get", "scope": "topic:main/private/7", "title": ""})
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn topic_watcher_commands_and_errors() {
    let (r, seen) = rig_tools(OK_REPLY, |req| {
        if req["cmd"] == "topic.deliver" {
            json!({"ok": true})
        } else {
            json!({"ok": false, "error": "nope"})
        }
    });
    let t = ConvKey::from_native(OWNER, 7);
    say(&r, OWNER, 7, 1, "/topic watcher gmail-inbox").await;
    say(&r, OWNER, 7, 2, "/topic watcher gmail-inbox off").await;
    say(&r, OWNER, 7, 3, "/topic reset").await;
    let got = texts(&r, &t, 3, 10).await;
    assert_eq!(
        got[0],
        "From now on its messages, reports and requests come here."
    );
    assert_eq!(got[1], "From now on they come to the main chat.");
    assert_eq!(got[2], "Not done: nope");
    let asked = requests(&seen);
    assert_eq!(
        asked[0],
        json!({"cmd": "topic.deliver", "scope": "watcher:main/gmail-inbox", "topic": "topic:main/private/7"})
    );
    assert_eq!(asked[1]["topic"], "");
    // in a group a watcher can't write
    let g = ConvKey::from_native(GROUP, 0);
    say(&r, GROUP, 0, 4, "/topic watcher x").await;
    assert_eq!(
        texts(&r, &g, 1, 5).await,
        vec!["A watcher's messages can go to topics of the private chat only."]
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_run_gets_its_topics_role_and_what_is_off_is_left_out() {
    let (r, seen) = rig_tools(
        &format!(
            "printf '%s\\n' \"$@\" > \"$PWD/argv.txt\"; cat > \"$PWD/prompt.txt\"; {OK_REPLY}"
        ),
        topic_reply,
    );
    say(&r, OWNER, 7, 1, "hi").await;
    assert_eq!(
        texts(&r, &ConvKey::from_native(OWNER, 7), 1, 10).await,
        vec!["hello **there**"]
    );
    let argv =
        std::fs::read_to_string(r.dir.join("workspace").join("argv.txt")).unwrap_or_default();
    assert!(
        argv.contains("The owner's instructions for this topic"),
        "{argv}"
    );
    assert!(argv.contains("Be brief."));
    assert!(
        argv.lines()
            .any(|l| l.ends_with("WebFetch") || l.contains("WebSearch,WebFetch")),
        "{argv}"
    );
    assert_eq!(
        requests(&seen)[0],
        json!({"cmd": "topic.get", "scope": "topic:main/private/7", "title": ""})
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn with_the_tools_service_away_the_owner_is_told_and_nothing_outside_is_allowed() {
    let r = rig(
        &format!("printf '%s\\n' \"$@\" > \"$PWD/argv.txt\"; cat > /dev/null; {OK_REPLY}"),
        false,
        0.0,
    );
    r.bot.wire(Extras {
        tg_socket: None,
        tools: Some(ToolsUse::new(&r.dir.join("missing.sock"))),
        ..Extras::default()
    });
    say(&r, OWNER, 0, 1, "hi").await;
    let got = texts(&r, &owner(), 2, 10).await;
    assert_eq!(
        got[0],
        "⚠️ The tools service isn't reachable. I work without web and Telegram reading for now."
    );
    let argv =
        std::fs::read_to_string(r.dir.join("workspace").join("argv.txt")).unwrap_or_default();
    for t in ["Bash(browse:*)", "Bash(tg-read:*)", "WebSearch", "WebFetch"] {
        assert!(argv.contains(t), "{t} not denied: {argv}");
    }
    r.bot.shutdown().await;
}

#[test]
fn tools_that_are_off_are_left_out_under_any_spelling() {
    let i = TopicInfo {
        scope: "t".to_owned(),
        role: String::new(),
        off: ["tg-read", "web", "browse"].map(str::to_owned).to_vec(),
        restricted: false,
        limited: false,
        known: true,
    };
    let tools: Vec<String> = [
        "Read",
        "WebFetch",
        "WebSearch",
        "Bash(tg-read:*)",
        "Bash(tg-read search:*)",
        "Bash(/usr/bin/browse:*)",
        "Bash(gmail:*)",
    ]
    .map(str::to_owned)
    .to_vec();
    assert_eq!(i.without(&tools), vec!["Read", "Bash(gmail:*)"]);
    let mut denied = i.denied();
    denied.sort();
    assert_eq!(
        denied,
        ["Bash(browse:*)", "Bash(tg-read:*)", "WebFetch", "WebSearch"]
    );
}

#[tokio::test]
async fn dashboard_link_goes_to_the_chat_and_info_shows_buttons_that_remove_a_grant() {
    let (r, seen) = rig_tools(OK_REPLY, |req| match req["cmd"].as_str() {
        Some("web.link") => json!({"ok": true, "url": "https://x/ampi/login?k=SECRET"}),
        Some("web.out") => json!({"ok": true}),
        Some("info.overview") => json!({"ok": true, "lines": ["name: A***", "phone: +3***"],
            "grants": [{"origin": "https://shop.example", "fields": "name,phone", "expires": 1_700_000_000}]}),
        Some("info.revoke_grant") => json!({"ok": true, "removed": true}),
        _ => json!({"ok": false, "error": "?"}),
    });
    say(&r, OWNER, 0, 1, "/dashboard").await;
    say(&r, OWNER, 0, 2, "/dashboard off").await;
    say(&r, OWNER, 0, 3, "/info").await;
    let got = texts(&r, &owner(), 3, 10).await;
    assert_eq!(
        got[0],
        "Your dashboard (works once, for 5 minutes; don't forward it):\nhttps://x/ampi/login?k=SECRET"
    );
    assert_eq!(got[1], "Signed out everywhere.");
    assert_eq!(
        got[2],
        "Personal info (masked; values never leave the server)\n\n• name: A***\n• phone: +3***\n\nFilled without asking (30 days):\n• https://shop.example: name,phone (until 2023-11-14)\n\nAdd or change entries on the server: ampi-tools info-set NAME (see docs, section 8e)."
    );
    let calls = r.fake.calls();
    let rows = calls
        .iter()
        .find_map(|c| match c {
            Call::SendChoices(_, _, rows) => Some(rows.clone()),
            _ => None,
        })
        .unwrap_or_default();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0][0].label, "🗑 https://shop.example");
    let data = rows[0][0].id.0.clone();
    assert!(data.starts_with("pi:") && data.len() == 15, "{data}");
    // the tap on that message removes the grant and edits the message
    let on = r
        .fake
        .delivered(&owner())
        .into_iter()
        .find(|d| d.text.starts_with("Personal info"))
        .map(|d| d.at)
        .unwrap_or_else(|| panic!("no message"));
    let shown = r.fake.delivered(&owner()).into_iter().find(|d| d.at == on);
    r.bot
        .on_event(Inbound::Press(channel::ButtonPress {
            id: PressId::from_native("press-1".to_owned()),
            from_owner: true,
            from_id: None,
            conv_kind: ConvKind::Direct,
            choice: channel::ChoiceId(data.clone()),
            on: Some(on),
            shown: shown.map(|d| channel::Shown {
                text: d.text,
                token: d.kept.unwrap_or_else(|| FormatToken::from_native("[]")),
            }),
            edited: false,
        }))
        .await;
    for _ in 0..100 {
        if requests(&seen)
            .iter()
            .any(|q| q["cmd"] == "info.revoke_grant")
        {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let revoke = requests(&seen)
        .into_iter()
        .find(|q| q["cmd"] == "info.revoke_grant")
        .unwrap_or_default();
    assert_eq!(
        revoke,
        json!({"cmd": "info.revoke_grant", "origin": "https://shop.example", "fields": "name,phone"})
    );
    // (the fake channel feeds the bot through `run`, which this rig does not start: press by hand)
    r.bot.shutdown().await;
}

#[tokio::test]
async fn info_and_dashboard_only_in_the_private_chat() {
    let (r, seen) = rig_tools(OK_REPLY, |_| json!({"ok": true}));
    let g = ConvKey::from_native(GROUP, 0);
    say(&r, GROUP, 0, 1, "/info").await;
    say(&r, GROUP, 0, 2, "/dashboard").await;
    assert_eq!(
        texts(&r, &g, 2, 5).await,
        vec![
            "Personal info is shown only in the private chat.",
            "The dashboard is only for the private chat."
        ]
    );
    assert!(requests(&seen).is_empty());
    r.bot.shutdown().await;
}

#[tokio::test]
async fn between_the_prompt_and_the_run_nothing_is_running_as_python_has_it() {
    // (Python pops `_running` after the prompt is built and sets it again before the run; the topic is asked in between)
    let r = rig(OK_REPLY, false, 0.0);
    let sock = r.dir.join("hang.sock");
    let listener = UnixListener::bind(&sock).unwrap_or_else(|e| panic!("{e}"));
    let held = tokio::spawn(async move {
        let mut open = Vec::new();
        while let Ok((s, _)) = listener.accept().await {
            open.push(s); // never answered: `topic.get` times out after 5 s
        }
    });
    r.bot.wire(Extras {
        tools: Some(ToolsUse::new(&sock)),
        ..Extras::default()
    });
    say(&r, OWNER, 0, 1, "hello").await;
    tokio::time::sleep(Duration::from_millis(500)).await;
    say(&r, OWNER, 0, 2, "/cancel").await;
    let got = texts(&r, &owner(), 1, 3).await;
    assert_eq!(got[0], "Nothing is running here.");
    // (and /reset goes through)
    say(&r, OWNER, 0, 3, "/reset").await;
    let got = texts(&r, &owner(), 2, 3).await;
    assert_eq!(got[1], "Context cleared. The next message starts fresh.");
    held.abort();
    r.bot.shutdown().await;
}
