//! The bot against `FakeChannel`, with a shell script for claude: routing, the commands, batching and the restart
//! message, a run, `/cancel`, the stubs. The byte-level behaviour is the contract tests' (`tests/contract`).

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use channel::testing::{Call, FakeChannel};
use channel::{
    Attachment, AttachmentHandle, AttachmentKind, Channel, ChannelError, ChannelId, Choice,
    Content, ConvKey, ConvKind, Conversation, FormatToken, Forward, ForwardOrigin, Fut, Inbound,
    Inbox, Message, MessageId, MessageRef, PressId, ReactionSet, SendFailed, Sent, UserRef,
};
use channel_telegram::ids::TelegramColumns;
use channel_telegram::reactions::reaction_set;

use super::*;
mod approvals;
mod attach;
mod quiet;
mod social;
mod tools;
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
    rig_on(script, reactions, batch_seconds, |f| f)
}

/// A rig whose bot talks to the fake through `wrap`.
fn rig_on(
    script: &str,
    reactions: bool,
    batch_seconds: f64,
    wrap: impl FnOnce(Arc<FakeChannel>) -> Arc<dyn Channel>,
) -> Rig {
    rig_with(script, reactions, batch_seconds, |_| {}, wrap)
}

/// A rig whose profile is changed by `tweak` first.
fn rig_with(
    script: &str,
    reactions: bool,
    batch_seconds: f64,
    tweak: impl FnOnce(&mut Profile),
    wrap: impl FnOnce(Arc<FakeChannel>) -> Arc<dyn Channel>,
) -> Rig {
    static N: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
    let dir = std::env::temp_dir().join(format!(
        "ampi-bot-{}-{}",
        std::process::id(),
        N.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
    ));
    let workspace = dir.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap_or_default();
    let mut profile = Profile {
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
    tweak(&mut profile);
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
    let bot = Bot::new(profile, wrap(fake.clone()), store, runner, None);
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
    say(&r, OWNER, 0, 3, "/help").await; // (a later marker: what came before it would have been answered first)
    assert_eq!(texts(&r, &owner(), 2, 5).await, vec![HELP_TEXT]);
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
    say(&r, OWNER, 0, 3, "/help").await; // (a later marker)
    assert_eq!(texts(&r, &owner(), 2, 5).await, vec![HELP_TEXT]);
    let calls = r.fake.calls();
    assert_eq!(
        calls
            .iter()
            .filter(|c| matches!(c, Call::SendChunked(..)))
            .count(),
        1
    );
    assert!(calls.iter().all(|c| !matches!(c, Call::Typing(_))));
    r.bot.shutdown().await;
}

#[tokio::test]
async fn the_watcher_commands_without_an_engine_say_they_are_for_the_private_chat_and_never_run_claude()
 {
    // (a bot that was not given a watcher UI answers as Python's `watch_ui is None` does)
    let r = rig(OK_REPLY, false, 0.0);
    say(&r, OWNER, 0, 1, "/watchers").await;
    say(&r, OWNER, 0, 2, "/watcher x").await;
    let got = texts(&r, &owner(), 2, 5).await;
    assert_eq!(got.len(), 2);
    assert!(
        got.iter()
            .all(|t| t == "Watchers are managed in the private chat."),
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

// --- the 2v review's findings --------------------------------------------------------------------------------------

/// What the claude script of [`SLOW_RUN`] wrote to `started`, one line per run.
fn runs_started(r: &Rig) -> usize {
    std::fs::read_to_string(r.dir.join("workspace").join("started"))
        .map(|s| s.lines().count())
        .unwrap_or(0)
}

const SLOW_RUN: &str = r#"cat >/dev/null; echo x >> "$PWD/started"; exec sleep 20"#;

async fn wait_for_run(r: &Rig) {
    for _ in 0..250 {
        if runs_started(r) >= 1 {
            return;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

/// B1: a message queued behind a running one never starts a claude run once the bridge stops (Python's shutdown
/// cancels a `_process` that waits for the conversation's lock), and the shutdown does not wait for one.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_queued_message_starts_no_run_during_shutdown() {
    let r = rig(SLOW_RUN, false, 0.0);
    say(&r, OWNER, 0, 1, "first").await;
    say(&r, OWNER, 0, 2, "second").await;
    wait_for_run(&r).await;
    assert_eq!(runs_started(&r), 1);
    let done = tokio::time::timeout(Duration::from_secs(8), r.bot.shutdown()).await;
    assert!(done.is_ok(), "shutdown did not finish within 8 s");
    assert_eq!(
        runs_started(&r),
        1,
        "a run started while the bridge stopped"
    );
}

/// B1, the second path (SF1): while the restart message of one batch is sent (slowly), the timer of another one
/// fires. That batch is not flushed into a run, and it is not lost either: it gets its restart message too.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_batch_whose_timer_fires_during_shutdown_starts_no_run_and_is_announced() {
    let r = rig_on(SLOW_RUN, false, 0.2, |f| {
        Slow::lagging(f, vec![("being restarted", Duration::from_millis(1200))])
    });
    let (a, b) = (
        ConvKey::from_native(GROUP, 0),
        ConvKey::from_native(GROUP, 9),
    );
    say(&r, GROUP, 0, 1, "a note").await;
    let mut m = message(GROUP, 9, 2, "another note", true);
    m.at.conv = b;
    r.bot.on_event(Inbound::Message(Box::new(m))).await;
    r.bot.shutdown().await; // (the first announcement takes 1.2 s: the other timer would fire in that time)
    for key in [a, b] {
        let got: Vec<String> = r.fake.delivered(&key).into_iter().map(|d| d.text).collect();
        assert_eq!(got, vec![RESTARTED.to_owned()], "{key:?}");
    }
    assert_eq!(runs_started(&r), 0);
    assert!(!r.bot.running(&a) && !r.bot.running(&b));
}

/// FakeChannel with delays: `send_file` takes the second field (an upload), and a text that contains one of the
/// third field's words waits for its time before it is sent.
struct Slow(Arc<FakeChannel>, Duration, Vec<(&'static str, Duration)>);

impl Slow {
    fn upload(f: Arc<FakeChannel>, took: Duration) -> Arc<dyn Channel> {
        Arc::new(Slow(f, took, Vec::new()))
    }

    fn lagging(f: Arc<FakeChannel>, lag: Vec<(&'static str, Duration)>) -> Arc<dyn Channel> {
        Arc::new(Slow(f, Duration::ZERO, lag))
    }
}

impl Channel for Slow {
    fn id(&self) -> ChannelId {
        self.0.id()
    }
    fn self_name(&self) -> Option<String> {
        self.0.self_name()
    }
    fn owner_conversation(&self) -> ConvKey {
        self.0.owner_conversation()
    }
    fn reaction_set(&self) -> Option<&ReactionSet> {
        self.0.reaction_set()
    }
    fn run<'a>(
        &'a self,
        inbox: Arc<dyn Inbox>,
        stop: channel::Cancel,
    ) -> Fut<'a, Result<(), ChannelError>> {
        self.0.run(inbox, stop)
    }
    fn send_chunked<'a>(
        &'a self,
        to: &'a ConvKey,
        c: Content,
    ) -> Fut<'a, Result<Vec<Sent>, SendFailed>> {
        let text = match &c {
            Content::Plain(t) | Content::Markdown { text: t, .. } => t.clone(),
            _ => String::new(),
        };
        let wait = self
            .2
            .iter()
            .find(|(word, _)| text.contains(word))
            .map(|(_, d)| *d);
        Box::pin(async move {
            if let Some(d) = wait {
                tokio::time::sleep(d).await;
            }
            self.0.send_chunked(to, c).await
        })
    }
    fn send_exact<'a>(
        &'a self,
        to: &'a ConvKey,
        t: &'a str,
    ) -> Fut<'a, Result<Sent, ChannelError>> {
        self.0.send_exact(to, t)
    }
    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        c: Content,
        r: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<Sent, ChannelError>> {
        self.0.send_choices(to, c, r)
    }
    fn edit<'a>(
        &'a self,
        at: &'a MessageRef,
        t: &'a str,
        k: Option<&'a FormatToken>,
    ) -> Fut<'a, Result<(), ChannelError>> {
        self.0.edit(at, t, k)
    }
    fn delete<'a>(&'a self, at: &'a MessageRef) -> Fut<'a, Result<(), ChannelError>> {
        self.0.delete(at)
    }
    fn answer_press<'a>(
        &'a self,
        p: &'a PressId,
        t: Option<&'a str>,
    ) -> Fut<'a, Result<(), ChannelError>> {
        self.0.answer_press(p, t)
    }
    fn typing<'a>(&'a self, to: &'a ConvKey) -> Fut<'a, Result<(), ChannelError>> {
        self.0.typing(to)
    }
    fn react<'a>(&'a self, at: &'a MessageRef, e: &'a str) -> Fut<'a, Result<(), ChannelError>> {
        self.0.react(at, e)
    }
    fn send_file<'a>(
        &'a self,
        to: &'a ConvKey,
        path: &'a std::path::Path,
        as_photo: bool,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            tokio::time::sleep(self.1).await;
            self.0.send_file(to, path, as_photo).await
        })
    }
    fn new_thread<'a>(
        &'a self,
        c: &'a ConvKey,
        t: &'a str,
    ) -> Fut<'a, Result<ConvKey, ChannelError>> {
        self.0.new_thread(c, t)
    }
    fn fetch<'a>(
        &'a self,
        a: &'a Attachment,
        d: &'a std::path::Path,
    ) -> Fut<'a, Result<(), ChannelError>> {
        self.0.fetch(a, d)
    }
}

/// S1: Python pops `_running[key]` right after `run_turn` (`bot.py:612-614`): a /cancel while the reply or its file is
/// being delivered answers "Nothing is running here.".
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cancel_while_a_file_is_uploaded_gets_an_answer() {
    let r = rig_on(
        r#"cat >/dev/null; printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"result":"here\nSEND_FILE: a.txt"}'"#,
        false,
        0.0,
        |f| Slow::upload(f, Duration::from_secs(2)),
    );
    std::fs::write(r.dir.join("workspace").join("a.txt"), "x").unwrap_or_default();
    say(&r, OWNER, 0, 1, "send me a.txt").await;
    assert_eq!(texts(&r, &owner(), 1, 10).await, vec!["here".to_owned()]);
    // the text is out; the file is being uploaded (2 s)
    assert!(!r.bot.running(&owner()));
    say(&r, OWNER, 0, 2, "/cancel").await;
    assert_eq!(
        texts(&r, &owner(), 2, 5).await,
        vec!["here".to_owned(), "Nothing is running here.".to_owned()]
    );
    r.bot.shutdown().await;
}

/// S2: `read_text` reads with universal newlines.
#[test]
fn group_instructions_read_crlf_and_cr_as_lf() {
    let r = rig(OK_REPLY, false, 0.0);
    let ws = r.dir.join("workspace");
    std::fs::create_dir_all(ws.join("groups")).unwrap_or_default();
    std::fs::write(
        ws.join("groups").join("clip.md"),
        "\r\nline one\r\nline two\rline three\r\n",
    )
    .unwrap_or_default();
    let p = &r.bot.profile;
    let out = crate::prompts::group_prompt(p, &p.groups[0], "Group").unwrap_or_default();
    assert!(!out.contains('\r'), "{out:?}");
    assert!(
        out.contains("line one\nline two\nline three\n\nIf there is nothing"),
        "{out:?}"
    );
}

/// S3: `outside` counts the messages that have a body, as Python's `bodies` does.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_forward_without_a_body_does_not_make_the_run_outside_content() {
    let r = rig(
        &format!("printf '%s\\n' \"$@\" > \"$PWD/args.txt\"; cat >/dev/null; {OK_REPLY}"),
        false,
        0.0,
    );
    say(&r, OWNER, 0, 1, "/protect").await;
    texts(&r, &owner(), 1, 5).await;
    let mut tagged = message(OWNER, 0, 2, "@fake_bot look", true);
    tagged.mentions_me = true;
    r.bot.on_event(Inbound::Message(Box::new(tagged))).await;
    // forwarded with nothing to read (a sticker): it goes with the tag, but has no body
    let mut sticker = message(OWNER, 0, 3, "", true);
    sticker.forward = Some(Forward {
        note: String::new(),
        origin: ForwardOrigin::Anonymous,
    });
    r.bot.on_event(Inbound::Message(Box::new(sticker))).await;
    assert_eq!(texts(&r, &owner(), 2, 15).await.len(), 2);
    let args =
        std::fs::read_to_string(r.dir.join("workspace").join("args.txt")).unwrap_or_default();
    assert!(!args.is_empty() && !args.contains("inbox/mail"), "{args}");
    r.bot.shutdown().await;
}

/// S4: the default title is in the local time zone (`zone::local` reads `TZ`, which its own test covers).
#[test]
fn the_default_title_is_in_the_given_zone() {
    let at = jiff::Timestamp::from_second(1_700_000_000).unwrap_or_default(); // 2023-11-14 22:13:20 UTC
    assert_eq!(
        default_title_at(at, &jiff::tz::TimeZone::UTC),
        "Chat 14 Nov 22:13"
    );
    let zone = jiff::tz::TimeZone::fixed(jiff::tz::offset(2));
    assert_eq!(default_title_at(at, &zone), "Chat 15 Nov 00:13");
}

/// A captioned photo is saved under `inbox/<date>/<time>_<name>` and the prompt lists it after the caption.
#[tokio::test]
async fn a_captioned_file_is_saved_and_listed_after_the_caption() {
    let r = rig(
        &format!("cat > \"$PWD/prompt.txt\"; {OK_REPLY}"),
        false,
        0.0,
    );
    let mut m = message(OWNER, 0, 1, "what is this?", true);
    m.text_is_caption = true;
    m.attachments = vec![Attachment {
        kind: AttachmentKind::Image,
        name: "photo_x.jpg".to_owned(),
        size: Some(10),
        duration: None,
        handle: AttachmentHandle::from_native("h"),
        transcript: None,
    }];
    r.bot.on_event(Inbound::Message(Box::new(m))).await;
    assert_eq!(
        texts(&r, &owner(), 1, 10).await,
        vec!["hello **there**".to_owned()]
    );
    let ws = r.dir.join("workspace");
    let prompt = std::fs::read_to_string(ws.join("prompt.txt")).unwrap_or_default();
    let (head, rest) = prompt.split_once("\n\n").unwrap_or_default();
    assert_eq!(head, "what is this?");
    let line = rest
        .strip_prefix("[Attachments saved in your working directory:]\n- ")
        .and_then(|l| l.strip_suffix("_photo_x.jpg (image)"))
        .unwrap_or_default();
    assert!(line.starts_with("inbox/20"), "{prompt}");
    let saved = ws.join(format!("{line}_photo_x.jpg"));
    assert_eq!(std::fs::read(saved).unwrap_or_default(), b"fake file");
    r.bot.shutdown().await;
}

#[test]
fn file_names_are_made_safe_as_python_does() {
    use super::attach::safe_name;
    assert_eq!(safe_name("a b/../c d.txt"), "c_d.txt");
    assert_eq!(safe_name("..."), "file");
    assert_eq!(safe_name(""), "file");
    assert_eq!(safe_name("dir/"), "dir");
    assert_eq!(safe_name("__x__"), "x");
    assert_eq!(safe_name("отчёт 1.pdf"), "отчёт_1.pdf");
    assert_eq!(safe_name(&"a".repeat(150)).len(), 100);
    assert_eq!(safe_name("x-y.tar.gz"), "x-y.tar.gz");
}
/// N2: "Dropped" is said first, then the run is stopped, so "Stopped." comes after it (`bot.py:1063-1068`).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cancel_says_dropped_before_stopped() {
    // ("Dropped" takes a second to send: a cancel that does not wait for it would be stopped first)
    let r = rig_on(SLOW_RUN, false, 0.5, |f| {
        Slow::lagging(f, vec![("Dropped", Duration::from_millis(1000))])
    });
    let g = ConvKey::from_native(GROUP, 0);
    say(&r, GROUP, 0, 1, "first").await;
    wait_for_run(&r).await;
    say(&r, GROUP, 0, 2, "second").await; // waits for company
    say(&r, GROUP, 0, 3, "/cancel").await;
    assert_eq!(
        texts(&r, &g, 2, 15).await,
        vec![
            "⏹ Dropped 1 message(s) that were waiting.".to_owned(),
            "⏹ Stopped.".to_owned()
        ]
    );
    r.bot.shutdown().await;
}

/// N-g(1): shutdown does not wait for a reply that is being delivered (Python cancels the whole task), but a run that
/// is stopped says "Stopped." as before.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn shutdown_ends_a_delivery_but_a_stopped_run_still_says_so() {
    let r = rig_on(
        r#"cat >/dev/null; printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"result":"here\nSEND_FILE: a.txt"}'"#,
        false,
        0.0,
        |f| Slow::upload(f, Duration::from_secs(60)),
    );
    std::fs::write(r.dir.join("workspace").join("a.txt"), "x").unwrap_or_default();
    say(&r, OWNER, 0, 1, "send me a.txt").await;
    assert_eq!(texts(&r, &owner(), 1, 10).await, vec!["here".to_owned()]);
    let done = tokio::time::timeout(Duration::from_secs(10), r.bot.shutdown()).await;
    assert!(done.is_ok(), "shutdown waited for the upload");

    let r = rig(SLOW_RUN, false, 0.0);
    say(&r, OWNER, 0, 1, "a long task").await;
    wait_for_run(&r).await;
    r.bot.shutdown().await;
    assert_eq!(
        r.fake
            .delivered(&owner())
            .into_iter()
            .map(|d| d.text)
            .collect::<Vec<_>>(),
        vec!["⏹ Stopped.".to_owned()]
    );
}

/// N-b: a stopped run counts as running until "Stopped." is sent (Python's `finally` comes after its handlers).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_stopped_run_is_running_until_it_has_said_so() {
    let r = rig_on(SLOW_RUN, false, 0.0, |f| {
        Slow::lagging(f, vec![("Stopped", Duration::from_millis(1500))])
    });
    say(&r, OWNER, 0, 1, "a long task").await;
    wait_for_run(&r).await;
    say(&r, OWNER, 0, 2, "/cancel").await;
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert!(
        r.bot.running(&owner()),
        "not running while it says Stopped."
    );
    assert_eq!(
        texts(&r, &owner(), 1, 10).await,
        vec!["⏹ Stopped.".to_owned()]
    );
    r.bot.shutdown().await;
    assert!(!r.bot.running(&owner()));
}
