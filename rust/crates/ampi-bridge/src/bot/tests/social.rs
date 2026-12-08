//! `/social` and the runs of a conversation in social mode.

use super::*;

const ARGV: &str = "printf '%s\\n' \"$@\" > \"$PWD/argv.txt\"; cat > /dev/null; ";

const PYTHON: &str = "/opt/venv/bin/python";

fn social_rig(script: &str, tools: &[&str]) -> Rig {
    let r = social_rig_without_python(script, tools);
    r.bot.wire(Extras {
        python: Some(PYTHON.into()),
        ..Extras::default()
    });
    r
}

fn social_rig_without_python(script: &str, tools: &[&str]) -> Rig {
    let tools: Vec<String> = tools.iter().map(|t| (*t).to_owned()).collect();
    rig_with(script, true, 0.0, move |p| p.allowed_tools = tools, |f| f)
}

fn argv(r: &Rig) -> String {
    std::fs::read_to_string(r.dir.join("workspace").join("argv.txt")).unwrap_or_default()
}

#[tokio::test]
async fn social_mode_is_set_by_the_owner_in_the_private_chat_only() {
    let r = social_rig(OK_REPLY, &["Read"]);
    say(&r, OWNER, 0, 1, "/social").await;
    say(&r, OWNER, 0, 2, "/social").await;
    let got = texts(&r, &owner(), 2, 5).await;
    assert!(got[0].starts_with("Social mode is on for this conversation: I can read Instagram"));
    assert_eq!(
        got[1],
        "This conversation is already in social mode (until /new)."
    );
    assert!(
        r.bot
            .store
            .get_or_create("main", &owner(), None)
            .is_ok_and(|c| c.social)
    );
    // in a group
    say(&r, OWNER, 0, 3, "/reset").await;
    let g = ConvKey::from_native(GROUP, 0);
    r.bot
        .on_event(Inbound::Message(Box::new(message(
            GROUP, 0, 4, "/social", true,
        ))))
        .await;
    assert_eq!(
        texts(&r, &g, 1, 5).await,
        vec!["Social mode is only for your private chat with me."]
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_social_run_has_only_the_social_server_and_leaves_no_trace() {
    let script = format!("{ARGV}{OK_REPLY}");
    let r = social_rig(&script, &["Read", "Bash(instagram:*)", "Bash(threads:*)"]);
    say(&r, OWNER, 0, 1, "/social").await;
    say(&r, OWNER, 0, 2, "show my feed").await;
    let got = texts(&r, &owner(), 2, 10).await;
    assert_eq!(got.len(), 2, "{got:?}");
    let argv = argv(&r);
    for want in [
        "mcp__social__instagram,mcp__social__threads",
        "assistant_bridge.social_mcp",
        "--tools",
        "--setting-sources",
        "WebFetch",
        "This conversation is in social mode",
    ] {
        assert!(argv.contains(want), "{want} missing: {argv}");
    }
    assert!(
        argv.contains(
            "--allowedTools
mcp__social__instagram,mcp__social__threads
"
        ),
        "{argv}"
    );
    // the server runs with exactly the interpreter the deployment named, nothing searched for
    assert!(
        argv.contains(&format!("\"command\": \"{PYTHON}\"")),
        "{argv}"
    );
    // nothing of it is in the chat logs, and what was sent is known as social
    let log = std::fs::read_dir(r.dir.join("workspace").join("chats"))
        .map(|d| d.count())
        .unwrap_or(0);
    assert_eq!(log, 0);
    let sent = r.fake.delivered(&owner());
    let reply = sent.last().map(|d| d.at.id);
    assert!(
        r.bot
            .store
            .is_social_message(&owner(), reply.as_ref())
            .unwrap_or(false)
    );
    // no reaction was asked for either
    assert!(!argv.contains("[message"), "{argv}");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn social_mode_without_a_tool_rule_runs_nothing_and_says_why() {
    let script = format!("{ARGV}{OK_REPLY}");
    let r = social_rig(&script, &["Read"]);
    say(&r, OWNER, 0, 1, "/social").await;
    say(&r, OWNER, 0, 2, "show my feed").await;
    let got = texts(&r, &owner(), 2, 10).await;
    assert_eq!(got[1], SOCIAL_NO_TOOLS);
    assert_eq!(argv(&r), "");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn without_an_interpreter_a_social_run_says_so_and_runs_nothing() {
    let script = format!("{ARGV}{OK_REPLY}");
    let r = social_rig_without_python(&script, &["Bash(instagram:*)"]);
    say(&r, OWNER, 0, 1, "/social").await;
    say(&r, OWNER, 0, 2, "show my feed").await;
    let got = texts(&r, &owner(), 2, 10).await;
    assert_eq!(got[1], SOCIAL_NO_PYTHON);
    assert_eq!(argv(&r), "");
    r.bot.shutdown().await;
}
