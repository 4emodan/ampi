//! The bot against `FakeChannel`, with a shell script for claude: routing, the commands, batching and the restart
//! message, a run, `/cancel`, the stubs. The byte-level behaviour is the contract tests' (`tests/contract`).

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use channel::testing::{Call, FakeChannel};
use channel::{
    Content, ConvKey, ConvKind, Conversation, Inbound, Inbox, Message, MessageId, MessageRef,
    UserRef,
};
use channel_telegram::ids::TelegramColumns;
use channel_telegram::reactions::reaction_set;

use super::*;
use crate::runner::Env;

const OWNER: i64 = 111;
const GROUP: i64 = -100_123;
const OK_REPLY: &str = r#"printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"result":"hello **there**"}'"#;

struct Rig {
    bot: Arc<Bot>,
    fake: Arc<FakeChannel>,
    dir: PathBuf,
}

impl Drop for Rig {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn rig(script: &str, reactions: bool, batch_seconds: f64) -> Rig {
    static N: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
    let dir = std::env::temp_dir().join(format!(
        "ampi-bot-{}-{}",
        std::process::id(),
        N.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
    ));
    let workspace = dir.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap_or_default();
    let profile = Profile {
        name: "main".to_owned(),
        bot_token_env: "T".to_owned(),
        bot_token: "123456:x".to_owned(),
        owner_ids: vec![OWNER],
        workspace,
        model: None,
        allowed_tools: vec!["Read".to_owned()],
        extra_args: Vec::new(),
        groups: vec![Group {
            chat_id: GROUP,
            name: "clip".to_owned(),
            batch_seconds,
            fresh_session: true,
        }],
        watchers: Vec::new(),
        timezone: "UTC".to_owned(),
        ask_permissions: false,
    };
    let store = Arc::new(
        Store::open(&dir.join("db.sqlite3"), Arc::new(TelegramColumns))
            .unwrap_or_else(|e| panic!("{e}")),
    );
    let mut env = Env::new();
    env.insert("PATH", "/usr/bin:/bin");
    let command = vec![
        "/bin/sh".to_owned(),
        "-c".to_owned(),
        script.to_owned(),
        "claude".to_owned(),
    ];
    let runner = Arc::new(Runner::new(&command, 20.0, 2, Some(env), None));
    let mut fake = FakeChannel::new(ConvKey::from_native(OWNER, 0));
    if reactions {
        fake = fake.with_reactions(reaction_set());
    }
    let fake = Arc::new(fake);
    let bot = Bot::new(profile, fake.clone(), store, runner, None);
    Rig { bot, fake, dir }
}

fn message(chat: i64, thread: i64, id: i64, text: &str, from_owner: bool) -> Message {
    let key = ConvKey::from_native(chat, thread);
    Message {
        at: MessageRef {
            conv: key,
            id: MessageId::from_native(id),
        },
        conv: Conversation {
            key,
            kind: if chat < 0 {
                ConvKind::Group
            } else {
                ConvKind::Direct
            },
            title: (chat < 0).then(|| "Group".to_owned()),
        },
        from_owner,
        sender: UserRef {
            label: "id=1 username=x".to_owned(),
        },
        note_to: key,
        text: text.to_owned(),
        text_is_caption: false,
        sent_at: Some(1_700_000_000),
        deferred: false,
        batch_key: None,
        mentions_me: false,
        replies_to_me: false,
        reply: None,
        forward: None,
        links: Vec::new(),
        notes: Vec::new(),
        attachments: Vec::new(),
        thread_title: None,
    }
}

async fn say(r: &Rig, chat: i64, thread: i64, id: i64, text: &str) {
    r.bot
        .on_event(Inbound::Message(Box::new(message(
            chat, thread, id, text, true,
        ))))
        .await;
}

/// The texts sent to a conversation, waiting up to `secs` for `n` of them.
async fn texts(r: &Rig, to: &ConvKey, n: usize, secs: u64) -> Vec<String> {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(secs);
    loop {
        let got: Vec<String> = r.fake.delivered(to).into_iter().map(|d| d.text).collect();
        if got.len() >= n || tokio::time::Instant::now() >= deadline {
            return got;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn owner() -> ConvKey {
    ConvKey::from_native(OWNER, 0)
}

#[tokio::test]
async fn help_and_start_answer_with_the_help_text_in_the_same_topic() {
    let r = rig(OK_REPLY, false, 0.0);
    let topic = ConvKey::from_native(OWNER, 777);
    for t in ["/start", "/HELP more words", "/help@fake_bot"] {
        say(&r, OWNER, 777, 1, t).await;
    }
    assert_eq!(texts(&r, &topic, 3, 5).await, vec![HELP_TEXT; 3]);
    // a command for another bot is not ours; an unknown command goes to claude
    say(&r, OWNER, 0, 2, "/help@some_other_bot").await;
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert!(r.fake.delivered(&owner()).is_empty());
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_stranger_and_an_unknown_group_get_nothing() {
    let r = rig(OK_REPLY, false, 0.0);
    r.bot
        .on_event(Inbound::Message(Box::new(message(
            OWNER,
            0,
            1,
            "let me in",
            false,
        ))))
        .await;
    say(&r, -999, 0, 2, "owner in a group that is not configured").await;
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert!(
        r.fake
            .calls()
            .iter()
            .all(|c| !matches!(c, Call::SendChunked(..) | Call::Typing(_)))
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn the_commands_not_ported_yet_say_so_and_never_run_claude() {
    let r = rig(OK_REPLY, false, 0.0);
    say(&r, OWNER, 0, 1, "/watchers").await;
    say(&r, OWNER, 0, 2, "/persona be brief").await;
    let got = texts(&r, &owner(), 2, 5).await;
    assert_eq!(got.len(), 2);
    assert!(
        got.iter()
            .all(|t| t.ends_with("is not ported yet in this build.")),
        "{got:?}"
    );
    assert!(!r.fake.calls().iter().any(|c| matches!(c, Call::Typing(_))));
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_plain_message_runs_claude_and_the_reply_is_sent_as_markdown() {
    let r = rig(&format!("cat > \"$PWD/prompt.txt\"; {OK_REPLY}"), true, 0.0);
    say(&r, OWNER, 0, 41, "hi").await;
    let got = texts(&r, &owner(), 1, 10).await;
    assert_eq!(got, vec!["hello **there**".to_owned()]);
    let prompt =
        std::fs::read_to_string(r.dir.join("workspace").join("prompt.txt")).unwrap_or_default();
    assert_eq!(prompt, "[message 41]\nhi");
    let calls = r.fake.calls();
    assert!(calls.iter().any(|c| matches!(
        c,
        Call::SendChunked(_, Content::Markdown { links: true, .. })
    )));
    // seen, then done
    let wanted = |e: &str| {
        calls
            .iter()
            .any(|c| matches!(c, Call::React(at, x) if at.id.native() == 41 && x == e))
    };
    for _ in 0..50 {
        if r.fake
            .calls()
            .iter()
            .filter(|c| matches!(c, Call::React(..)))
            .count()
            >= 2
        {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let calls = r.fake.calls();
    let reacts: Vec<&str> = calls
        .iter()
        .filter_map(|c| {
            if let Call::React(_, e) = c {
                Some(e.as_str())
            } else {
                None
            }
        })
        .collect();
    assert_eq!(reacts, vec!["👀", "👌"], "{}", wanted("👀"));
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_failed_run_says_why_in_plain_text() {
    let r = rig(
        r#"cat >/dev/null; printf '%s\n' '{"type":"result","subtype":"error_max_turns","is_error":true,"result":""}'"#,
        false,
        0.0,
    );
    say(&r, OWNER, 0, 1, "hi").await;
    let got = texts(&r, &owner(), 1, 10).await;
    assert_eq!(got, vec!["⚠️ error_max_turns".to_owned()]);
    assert!(
        r.fake
            .calls()
            .iter()
            .any(|c| matches!(c, Call::SendChunked(_, Content::Plain(_))))
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn cancel_stops_the_run_and_nothing_running_says_so() {
    let r = rig("cat >/dev/null; exec sleep 30", false, 0.0);
    say(&r, OWNER, 0, 1, "/cancel").await;
    assert_eq!(
        texts(&r, &owner(), 1, 5).await,
        vec!["Nothing is running here.".to_owned()]
    );
    say(&r, OWNER, 0, 2, "a long task").await;
    for _ in 0..100 {
        if r.bot.running(&owner()) && r.fake.calls().iter().any(|c| matches!(c, Call::Typing(_))) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    say(&r, OWNER, 0, 3, "/cancel").await;
    let got = texts(&r, &owner(), 2, 15).await;
    assert_eq!(
        got,
        vec![
            "Nothing is running here.".to_owned(),
            "⏹ Stopped.".to_owned()
        ]
    );
    r.bot.shutdown().await;
    assert!(!r.bot.running(&owner()));
}

#[tokio::test]
async fn messages_of_a_group_wait_and_are_announced_once_per_conversation_when_the_bridge_stops() {
    let r = rig(OK_REPLY, false, 60.0);
    for (i, thread) in [(1, 0), (2, 0), (3, 9)] {
        let mut m = message(GROUP, thread, i, "a note", true);
        if thread != 0 {
            m.at.conv = ConvKey::from_native(GROUP, thread);
        }
        r.bot.on_event(Inbound::Message(Box::new(m))).await;
    }
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert!(r.fake.delivered(&ConvKey::from_native(GROUP, 0)).is_empty());
    r.bot.shutdown().await;
    for thread in [0, 9] {
        assert_eq!(
            r.fake
                .delivered(&ConvKey::from_native(GROUP, thread))
                .into_iter()
                .map(|d| d.text)
                .collect::<Vec<_>>(),
            vec![RESTARTED.to_owned()]
        );
    }
}

#[tokio::test]
async fn cancel_drops_what_waits_and_says_how_many() {
    let r = rig(OK_REPLY, false, 60.0);
    say(&r, GROUP, 0, 1, "one").await;
    say(&r, GROUP, 0, 2, "two").await;
    say(&r, GROUP, 0, 3, "/cancel").await;
    let got = texts(&r, &ConvKey::from_native(GROUP, 0), 1, 5).await;
    assert_eq!(
        got,
        vec!["⏹ Dropped 2 message(s) that were waiting.".to_owned()]
    );
    r.bot.shutdown().await;
    assert_eq!(r.fake.delivered(&ConvKey::from_native(GROUP, 0)).len(), 1); // (no restart message)
}

#[tokio::test]
async fn a_group_batch_runs_once_with_every_note_as_an_item() {
    let r = rig(
        &format!("cat > \"$PWD/prompt.txt\"; {OK_REPLY}"),
        false,
        0.2,
    );
    say(&r, GROUP, 0, 1, "first").await;
    say(&r, GROUP, 0, 2, "second").await;
    let got = texts(&r, &ConvKey::from_native(GROUP, 0), 1, 10).await;
    assert_eq!(got.len(), 1);
    let prompt =
        std::fs::read_to_string(r.dir.join("workspace").join("prompt.txt")).unwrap_or_default();
    assert_eq!(
        prompt,
        "--- Item 1 of 2 ---\nfirst\n\n--- Item 2 of 2 ---\nsecond"
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn protect_status_reset_model_and_react_work_on_the_store() {
    let r = rig(OK_REPLY, true, 0.0);
    let k = owner();
    say(&r, OWNER, 0, 1, "/protect").await;
    let t = texts(&r, &k, 1, 5).await;
    assert!(
        t[0].starts_with(
            "Protected: in this chat (not its topics) I act only on messages that tag @fake_bot"
        ),
        "{t:?}"
    );
    say(&r, OWNER, 0, 2, "/model sonnet").await;
    say(&r, OWNER, 0, 3, "/model bad name").await;
    say(&r, OWNER, 0, 4, "/react off").await;
    say(&r, OWNER, 0, 5, "/status").await;
    let t = texts(&r, &k, 5, 5).await;
    assert_eq!(t[1], "Model for this conversation: sonnet");
    assert_eq!(t[2], "That doesn't look like a model name.");
    assert_eq!(
        t[3],
        "Reactions on your messages here are off. /react on changes it."
    );
    assert!(
        t[4].starts_with("Profile: main\nConversation: main chat\nSession: "),
        "{}",
        t[4]
    );
    assert!(t[4].contains("Model: sonnet\nPersona: default\nProtected: yes, I answer only when tagged\nSocial mode: off\nRunning now: no\nRuns: 0 (0 failed)"), "{}", t[4]);
    say(&r, OWNER, 0, 6, "/reset").await;
    say(&r, OWNER, 0, 7, "/protect off").await;
    let t = texts(&r, &k, 7, 5).await;
    assert_eq!(t[5], "Context cleared. The next message starts fresh.");
    assert_eq!(t[6], "No longer protected: this chat (not its topics).");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn in_a_protected_chat_only_a_tagged_message_runs_and_it_waits_for_company() {
    let r = rig(
        &format!("cat > \"$PWD/prompt.txt\"; {OK_REPLY}"),
        false,
        0.0,
    );
    say(&r, OWNER, 0, 1, "/protect").await;
    texts(&r, &owner(), 1, 5).await;
    say(&r, OWNER, 0, 2, "not for you").await; // dropped at once
    let mut tagged = message(OWNER, 0, 3, "@fake_bot look", true);
    tagged.mentions_me = true;
    r.bot.on_event(Inbound::Message(Box::new(tagged))).await;
    // it waits PROTECT_SECONDS (3 s), then runs alone
    assert_eq!(texts(&r, &owner(), 2, 15).await.len(), 2);
    let prompt =
        std::fs::read_to_string(r.dir.join("workspace").join("prompt.txt")).unwrap_or_default();
    assert_eq!(prompt, "@fake_bot look");
    r.bot.shutdown().await;
}

#[test]
fn commands_are_split_as_python_splits_them() {
    assert_eq!(split_command("/help"), ("help", String::new()));
    assert_eq!(split_command("/model  a b"), ("model", " a b".to_owned()));
    assert_eq!(
        split_command("/persona\nline one\nline two"),
        ("persona", "line one\nline two".to_owned())
    );
    assert_eq!(
        split_command("/Topic@Bot  role x"),
        ("Topic@Bot", "role x".to_owned())
    );
    assert_eq!(
        split_command("/status\nfoo"),
        ("status\nfoo", String::new())
    );
    assert!(is_command("watchers") && !is_command("nosuchcommand") && !is_command("status\nfoo"));
}

#[test]
fn items_are_joined_and_files_are_found() {
    assert_eq!(join_items(&["a"]), "a");
    assert_eq!(
        join_items(&["a", "b"]),
        "--- Item 1 of 2 ---\na\n\n--- Item 2 of 2 ---\nb"
    );
    let (text, files) = split_send_files("here\n  SEND_FILE: `out/a.png`  \nand\nSEND_FILE: b.txt");
    assert_eq!(text, "here\n\nand");
    assert_eq!(files, vec!["out/a.png".to_owned(), "b.txt".to_owned()]);
    assert_eq!(split_send_files("nothing"), ("nothing".to_owned(), vec![]));
    assert!(default_title().starts_with("Chat "));
}
