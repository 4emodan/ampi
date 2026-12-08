//! The permission socket and broker, end to end: the broker runs on a temporary socket with a fake owner, driven
//! by the real `permission-mcp` binary where the whole path matters and by the socket protocol directly where a
//! byte level case needs it. The cases are those of `tests/contract/test_bridge_permissions.py` and the package
//! socket cases of `test_bridge_slice.py` (what the 2v bridge must pass later), plus the S4 cases.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use ampi_bridge::permissions::{AskOwner, PermissionBroker, RunGuard};
use channel::{
    ButtonPress, ChannelError, Choice, ChoiceId, ConvKey, ConvKind, ErrorKind, Fut, MessageId,
    MessageRef, PressId,
};
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};

const OWNER_CHAT: i64 = 100;

fn main_conv() -> ConvKey {
    ConvKey::from_native(OWNER_CHAT, 0)
}

// --- the owner ----------------------------------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct Shown {
    to: ConvKey,
    text: String,
    rows: Vec<Vec<Choice>>,
    at: MessageRef,
}

#[derive(Default)]
struct Seen {
    shown: Vec<Shown>,
    edits: Vec<(MessageRef, String)>,
    recorded: Vec<String>,
    answers: Vec<(String, Option<String>)>,
}

struct FakeOwner {
    seen: Mutex<Seen>,
    next: AtomicU64,
    /// Topics (threads other than 0) the "platform" refuses, as Telegram does for a deleted topic.
    refuse_threads: bool,
    /// Every send fails.
    refuse_all: bool,
    /// Milliseconds an edit of a message takes (a slow network).
    edit_delay_ms: AtomicU64,
}

impl FakeOwner {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            seen: Mutex::new(Seen::default()),
            next: AtomicU64::new(500),
            refuse_threads: false,
            refuse_all: false,
            edit_delay_ms: AtomicU64::new(0),
        })
    }
    fn with(refuse_threads: bool, refuse_all: bool) -> Arc<Self> {
        Arc::new(Self {
            seen: Mutex::new(Seen::default()),
            next: AtomicU64::new(500),
            refuse_threads,
            refuse_all,
            edit_delay_ms: AtomicU64::new(0),
        })
    }
    fn shown(&self) -> Vec<Shown> {
        self.seen.lock().unwrap().shown.clone()
    }
    fn edits(&self) -> Vec<(MessageRef, String)> {
        self.seen.lock().unwrap().edits.clone()
    }
    fn recorded(&self) -> Vec<String> {
        self.seen.lock().unwrap().recorded.clone()
    }
    fn answers(&self) -> Vec<(String, Option<String>)> {
        self.seen.lock().unwrap().answers.clone()
    }
}

impl AskOwner for FakeOwner {
    fn owner(&self) -> ConvKey {
        main_conv()
    }
    fn same_chat(&self, a: &ConvKey, b: &ConvKey) -> bool {
        a.native().0 == b.native().0
    }
    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        text: &'a str,
        rows: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<MessageRef, ChannelError>> {
        Box::pin(async move {
            if self.refuse_all {
                return Err(ChannelError::new(
                    ErrorKind::Transient,
                    "sendMessage",
                    "network error",
                ));
            }
            if self.refuse_threads && !to.is_main() {
                return Err(ChannelError::new(
                    ErrorKind::Refused,
                    "sendMessage",
                    "message thread not found",
                ));
            }
            let id = self.next.fetch_add(1, Ordering::SeqCst);
            let at = MessageRef {
                conv: *to,
                id: MessageId::from_native(i64::try_from(id).unwrap()),
            };
            self.seen.lock().unwrap().shown.push(Shown {
                to: *to,
                text: text.to_owned(),
                rows: rows.to_vec(),
                at,
            });
            Ok(at)
        })
    }
    fn edit<'a>(&'a self, at: &'a MessageRef, text: &'a str) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            let delay = self.edit_delay_ms.load(Ordering::SeqCst);
            if delay > 0 {
                tokio::time::sleep(Duration::from_millis(delay)).await;
            }
            self.seen.lock().unwrap().edits.push((*at, text.to_owned()));
            Ok(())
        })
    }
    fn answer_press<'a>(&'a self, press: &'a PressId, text: Option<&'a str>) -> Fut<'a, ()> {
        Box::pin(async move {
            self.seen
                .lock()
                .unwrap()
                .answers
                .push((press.native().to_owned(), text.map(str::to_owned)));
        })
    }
    fn record<'a>(&'a self, text: &'a str) -> Fut<'a, ()> {
        Box::pin(async move { self.seen.lock().unwrap().recorded.push(text.to_owned()) })
    }
}

// --- the harness ----------------------------------------------------------------------------------------------------

fn dir() -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-perm-rs-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(&p).unwrap();
    p.canonicalize().unwrap()
}

struct Rig {
    dir: PathBuf,
    sock: PathBuf,
    owner: Arc<FakeOwner>,
    broker: Arc<PermissionBroker>,
    stop: Option<tokio::sync::oneshot::Sender<()>>,
    task: Option<tokio::task::JoinHandle<()>>,
}

impl Rig {
    async fn new(timeout: f64, pkg: Option<&Path>) -> Rig {
        Rig::with_owner(FakeOwner::new(), timeout, pkg).await
    }

    async fn with_owner(owner: Arc<FakeOwner>, timeout: f64, pkg: Option<&Path>) -> Rig {
        let dir = dir();
        let sock = dir.join("permission-main.sock");
        let broker = PermissionBroker::new(
            owner.clone(),
            sock.clone(),
            pkg.map(|p| p.to_string_lossy().into_owned()),
            timeout,
        );
        let server = broker.bind().unwrap();
        let (tx, rx) = tokio::sync::oneshot::channel::<()>();
        let b = Arc::clone(&broker);
        let task = tokio::spawn(async move {
            b.serve(server, async {
                let _ = rx.await;
            })
            .await
            .unwrap();
        });
        Rig {
            dir,
            sock,
            owner,
            broker,
            stop: Some(tx),
            task: Some(task),
        }
    }

    fn run(&self) -> RunGuard {
        self.broker.run("private chat", false, main_conv()).unwrap()
    }

    async fn connect(&self) -> UnixStream {
        UnixStream::connect(&self.sock).await.unwrap()
    }

    /// One request; the reply as parsed JSON, or `None` if the connection was closed without one.
    async fn ask(&self, req: &Value) -> Option<Value> {
        let mut s = self.connect().await;
        s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
        read_reply(&mut s).await
    }

    async fn stop(mut self) {
        if let Some(tx) = self.stop.take() {
            let _ = tx.send(());
        }
        if let Some(t) = self.task.take() {
            t.await.unwrap();
        }
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

async fn read_reply(s: &mut UnixStream) -> Option<Value> {
    let mut buf = Vec::new();
    tokio::time::timeout(Duration::from_secs(20), s.read_to_end(&mut buf))
        .await
        .expect("no reply or close in time")
        .unwrap_or_default();
    if buf.is_empty() {
        return None;
    }
    assert_eq!(buf.last(), Some(&b'\n'));
    Some(serde_json::from_slice(&buf).unwrap())
}

async fn until<T>(mut f: impl FnMut() -> Option<T>) -> T {
    for _ in 0..1000 {
        if let Some(v) = f() {
            return v;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("the condition never became true");
}

fn permission(token: &str) -> Value {
    json!({"cmd": "permission", "run": token, "tool": "Bash", "input": {"command": "ls -la", "description": "list"}})
}

/// A tap on button `which` (0 approve, 1 reject) of the `n`th message shown.
fn press_of(owner: &FakeOwner, n: usize, which: usize) -> ButtonPress {
    let s = owner.shown()[n].clone();
    ButtonPress {
        id: PressId::from_native(format!("p{n}{which}")),
        from_owner: true,
        from_id: Some("1".to_owned()),
        conv_kind: ConvKind::Direct,
        choice: s.rows[0][which].id.clone(),
        on: Some(s.at),
        shown: None,
        edited: false,
    }
}

async fn tap(rig: &Rig, press: &ButtonPress) -> Option<String> {
    let _ = rig.broker.handle_press(press).await;
    let want = press.id.native().to_owned();
    rig.owner
        .answers()
        .into_iter()
        .rev()
        .find(|(id, _)| *id == want)
        .unwrap()
        .1
}

fn nonce_of(s: &Shown) -> String {
    s.rows[0][0].id.0.split(':').nth(2).unwrap().to_owned()
}

// --- the real MCP server ------------------------------------------------------------------------------------------------

/// `target/<profile>/permission-mcp`: built if it is not there (a workspace `cargo test` builds the binary only as a
/// test harness).
fn mcp_binary() -> PathBuf {
    static BIN: std::sync::OnceLock<PathBuf> = std::sync::OnceLock::new();
    BIN.get_or_init(build_mcp_binary).clone()
}

fn build_mcp_binary() -> PathBuf {
    let exe = std::env::current_exe().unwrap();
    let bin = exe
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .join("permission-mcp");
    if !bin.exists() {
        let cargo = std::env::var_os("CARGO").unwrap_or_else(|| "cargo".into());
        let mut cmd = std::process::Command::new(cargo);
        cmd.args(["build", "-p", "permission-mcp", "--locked", "--offline"]);
        if !cfg!(debug_assertions) {
            cmd.arg("--release");
        }
        let status = cmd.status().unwrap();
        assert!(status.success(), "building permission-mcp");
    }
    assert!(bin.exists(), "{} was not built", bin.display());
    bin
}

struct Mcp {
    child: Child,
    stdin: ChildStdin,
    out: BufReader<ChildStdout>,
}

impl Mcp {
    fn start(sock: &Path, token: &str) -> Mcp {
        let mut child = Command::new(mcp_binary())
            .env("AMPI_PERMISSION_SOCKET", sock)
            .env("AMPI_RUN", token)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let stdin = child.stdin.take().unwrap();
        let out = BufReader::new(child.stdout.take().unwrap());
        Mcp { child, stdin, out }
    }

    async fn call(&mut self, id: u64, name: &str, args: &Value) -> Value {
        let msg = json!({"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": args}});
        self.stdin
            .write_all(format!("{msg}\n").as_bytes())
            .await
            .unwrap();
        self.stdin.flush().await.unwrap();
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(30), self.out.read_line(&mut line))
            .await
            .expect("the MCP server did not answer")
            .unwrap();
        let v: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(v["id"], json!(id));
        v["result"].clone()
    }

    fn approve_args() -> Value {
        json!({"tool_name": "Bash", "input": {"command": "ls -la", "description": "list"}})
    }
}

fn decision(result: &Value) -> Value {
    assert_eq!(result["isError"], json!(false), "{result}");
    serde_json::from_str(result["content"][0]["text"].as_str().unwrap()).unwrap()
}

// --- the cases of test_bridge_permissions.py ------------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_owner_approves_a_request_with_the_pm_button() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let mut mcp = Mcp::start(&rig.sock, run.token());
    let call = tokio::spawn(async move { mcp.call(1, "approve", &Mcp::approve_args()).await });
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    assert_eq!(
        shown.text,
        "\u{1f510} Ampi asks permission (#1, from the private chat)\n\nRun a command:\n\nls -la\n\n(list)"
    );
    assert_eq!(shown.to, main_conv());
    let labels: Vec<_> = shown.rows[0].iter().map(|c| c.label.as_str()).collect();
    assert_eq!(labels, ["\u{2705} Approve", "\u{274c} Reject"]);
    let nonce = nonce_of(&shown);
    assert_eq!(nonce.len(), 16);
    assert!(
        nonce
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    );
    assert_eq!(shown.rows[0][0].id.0, format!("pm:1:{nonce}:y"));
    assert_eq!(shown.rows[0][1].id.0, format!("pm:1:{nonce}:n"));

    // taps that are not accepted: a stranger, a wrong nonce, another message, an edited message, another chat
    let ok = press_of(&rig.owner, 0, 0);
    let mut stranger = ok.clone();
    stranger.id = PressId::from_native("stranger");
    stranger.from_owner = false;
    assert_eq!(tap(&rig, &stranger).await, None);
    let mut bad = ok.clone();
    bad.id = PressId::from_native("badnonce");
    bad.choice = ChoiceId(format!("pm:1:{}:y", "0".repeat(16)));
    assert_eq!(
        tap(&rig, &bad).await.as_deref(),
        Some("This request is closed.")
    );
    let mut other = ok.clone();
    other.id = PressId::from_native("othermsg");
    other.on = Some(MessageRef {
        conv: shown.at.conv,
        id: MessageId::from_native(shown.at.id.native() + 50),
    });
    assert_eq!(
        tap(&rig, &other).await.as_deref(),
        Some("This request is closed.")
    );
    let mut edited = ok.clone();
    edited.id = PressId::from_native("edited");
    edited.edited = true;
    assert_eq!(
        tap(&rig, &edited).await.as_deref(),
        Some("This request is closed.")
    );
    let mut elsewhere = ok.clone();
    elsewhere.id = PressId::from_native("elsewhere");
    elsewhere.on = Some(MessageRef {
        conv: ConvKey::from_native(OWNER_CHAT + 1, 0),
        id: shown.at.id,
    });
    assert_eq!(tap(&rig, &elsewhere).await, None);
    let mut group = ok.clone();
    group.id = PressId::from_native("group");
    group.conv_kind = ConvKind::Group;
    assert_eq!(tap(&rig, &group).await, None);
    let mut garbled = ok.clone();
    garbled.id = PressId::from_native("garbled");
    garbled.choice = ChoiceId("pm:1:y".to_owned());
    assert_eq!(tap(&rig, &garbled).await, None);
    assert!(!call.is_finished(), "still waiting for the owner");

    assert_eq!(tap(&rig, &ok).await.as_deref(), Some("Allowed"));
    let result = call.await.unwrap();
    assert_eq!(
        decision(&result),
        json!({"behavior": "allow", "updatedInput": {"command": "ls -la", "description": "list"}})
    );
    let edits = until(|| Some(rig.owner.edits()).filter(|e| !e.is_empty())).await;
    assert_eq!(edits[0].0, shown.at);
    assert_eq!(edits[0].1, format!("{}\n\n\u{2705} Allowed", shown.text));
    assert_eq!(
        rig.owner.seen.lock().unwrap().recorded,
        [edits[0].1.clone()]
    );
    // a second tap on the same request
    assert_eq!(
        tap(&rig, &ok).await.as_deref(),
        Some("This request is closed.")
    );
    drop(run);
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_owner_rejects_a_request() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let mut mcp = Mcp::start(&rig.sock, run.token());
    let call = tokio::spawn(async move { mcp.call(7, "approve", &Mcp::approve_args()).await });
    until(|| rig.owner.shown().first().cloned()).await;
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 1)).await.as_deref(),
        Some("Rejected")
    );
    let d = decision(&call.await.unwrap());
    assert_eq!(d["behavior"], "deny");
    assert!(
        d["message"]
            .as_str()
            .unwrap()
            .starts_with("The owner rejected this. Don't retry it")
    );
    let edits = until(|| Some(rig.owner.edits()).filter(|e| !e.is_empty())).await;
    assert!(edits[0].1.ends_with("\n\n\u{274c} Rejected"));
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn no_answer_in_time_denies_and_closes_the_request() {
    // (virtual time is not usable with real sockets: the 10 s read limit would fire while the test waits for I/O)
    let rig = Rig::new(0.3, None).await;
    let run = rig.run();
    let mut mcp = Mcp::start(&rig.sock, run.token());
    let result = mcp.call(1, "approve", &Mcp::approve_args()).await;
    let d = decision(&result);
    assert_eq!(d["behavior"], "deny");
    assert_eq!(
        d["message"],
        "No answer from the owner (they didn't reply in time, or the task ended). Don't retry; say in your reply what you need."
    );
    let shown = rig.owner.shown()[0].clone();
    let edits = rig.owner.edits();
    assert_eq!(edits.len(), 1);
    assert_eq!(
        edits[0].1,
        format!(
            "{}\n\n\u{231b} No answer in 0 min; not allowed.",
            shown.text
        )
    );
    // the late tap
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("This request is closed.")
    );
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_run_that_ends_withdraws_its_request() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let token = run.token().to_owned();
    let req = permission(&token);
    let ask = {
        let sock = rig.sock.clone();
        tokio::spawn(async move {
            let mut s = UnixStream::connect(&sock).await.unwrap();
            s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
            read_reply(&mut s).await
        })
    };
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    drop(run);
    let reply = ask.await.unwrap().unwrap();
    assert_eq!(reply["allow"], false);
    assert!(
        reply["message"]
            .as_str()
            .unwrap()
            .starts_with("No answer from the owner")
    );
    let edits = until(|| Some(rig.owner.edits()).filter(|e| !e.is_empty())).await;
    assert_eq!(
        edits[0].1,
        format!("{}\n\n\u{23f9} Withdrawn (the task ended).", shown.text)
    );
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("This request is closed.")
    );
    // and the token is no good any more
    let reply = rig.ask(&permission(&token)).await.unwrap();
    assert_eq!(
        reply,
        json!({"allow": false, "error": "This request doesn't come from a running task; ignored."})
    );
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_mcp_side_going_away_withdraws_the_request() {
    // S4: a half-close of the write side counts as "gone" (EOF only), exactly as Python's `reader.read()` does.
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    s.shutdown().await.unwrap();
    assert!(
        read_reply(&mut s).await.is_none(),
        "no reply to a caller that is gone"
    );
    let edits = until(|| Some(rig.owner.edits()).filter(|e| !e.is_empty())).await;
    assert_eq!(
        edits[0].1,
        format!("{}\n\n\u{23f9} Withdrawn (the task ended).", shown.text)
    );
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("This request is closed.")
    );
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_request_and_an_instant_half_close_is_withdrawn_or_never_shown() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    s.shutdown().await.unwrap();
    assert!(read_reply(&mut s).await.is_none());
    tokio::time::sleep(Duration::from_millis(200)).await;
    // whatever was shown has been closed
    assert_eq!(rig.owner.shown().len(), rig.owner.edits().len());
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn bytes_after_the_request_are_ignored_not_a_withdrawal() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\nextra bytes\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    until(|| rig.owner.shown().first().cloned()).await;
    s.write_all(b"and more\n").await.unwrap();
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert!(rig.owner.edits().is_empty(), "not withdrawn");
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("Allowed")
    );
    assert_eq!(read_reply(&mut s).await, Some(json!({"allow": true})));
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_request_that_cannot_be_used_is_closed_silently() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    for raw in [
        &b"{nope\n"[..],
        b"\n",
        b"",
        b"[1, 2]\n",
        b"\"text\"\n",
        b"{\"cmd\": \"permission\", \"run\": \"x\"} trailing\n",
        b"NaN\n",
    ] {
        let mut s = rig.connect().await;
        s.write_all(raw).await.unwrap();
        s.shutdown().await.unwrap();
        assert!(read_reply(&mut s).await.is_none(), "{raw:?}");
    }
    // one byte over the limit, then exactly at it
    let over = format!(
        "{{\"cmd\": \"x\", \"pad\": \"{}\"}}",
        "a".repeat(1024 * 1024)
    );
    let mut s = rig.connect().await;
    s.write_all(format!("{over}\n").as_bytes()).await.unwrap();
    assert!(read_reply(&mut s).await.is_none(), "oversize");
    let head = format!(
        "{{\"run\": \"{}\", \"cmd\": \"x\", \"pad\": \"",
        run.token()
    );
    let fill = 1024 * 1024 - head.len() - 2;
    let exact = format!("{head}{}\"}}", "a".repeat(fill));
    assert_eq!(exact.len(), 1024 * 1024);
    let reply = rig.ask(&serde_json::from_str(&exact).unwrap()).await;
    assert_eq!(
        reply,
        Some(json!({"allow": false, "error": "unknown request"}))
    );
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_slow_request_is_closed_silently() {
    let rig = Rig::new(600.0, None).await;
    let mut s = rig.connect().await;
    s.write_all(b"{\"cmd\": ").await.unwrap(); // and never the rest
    let started = std::time::Instant::now();
    assert!(read_reply(&mut s).await.is_none());
    let took = started.elapsed();
    assert!(
        took >= Duration::from_secs(9) && took < Duration::from_secs(15),
        "{took:?}"
    );
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn unknown_tokens_and_requests_are_refused() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let t = run.token().to_owned();
    let gone =
        json!({"allow": false, "error": "This request doesn't come from a running task; ignored."});
    assert_eq!(
        rig.ask(&permission("not-a-token")).await,
        Some(gone.clone())
    );
    assert_eq!(
        rig.ask(&json!({"cmd": "permission", "tool": "Bash"})).await,
        Some(gone.clone())
    );
    assert_eq!(
        rig.ask(&json!({"cmd": "permission", "run": 5})).await,
        Some(gone)
    );
    assert_eq!(
        rig.ask(&json!({"cmd": "mystery", "run": t})).await,
        Some(json!({"allow": false, "error": "unknown request"}))
    );
    assert_eq!(
        rig.ask(&json!({"run": t})).await,
        Some(json!({"allow": false, "error": "unknown request"}))
    );
    for packages in [
        json!(["Not A Package"]),
        json!([]),
        json!("vim"),
        json!(["vim", 5]),
        json!(null),
    ] {
        let reply = rig
            .ask(&json!({"cmd": "packages", "run": t, "packages": packages}))
            .await
            .unwrap();
        assert_eq!(
            reply,
            json!({"ok": false, "text": "Give 1-10 Ubuntu package names (lowercase, e.g. librsvg2-bin)."})
        );
    }
    let eleven: Vec<String> = (0..11).map(|i| format!("p{i}")).collect();
    let reply = rig
        .ask(&json!({"cmd": "packages", "run": t, "packages": eleven}))
        .await
        .unwrap();
    assert_eq!(reply["ok"], false);
    assert!(
        rig.owner.shown().is_empty(),
        "nothing was shown to the owner"
    );
    // a request that is too long to show
    let long = json!({"cmd": "permission", "run": t, "tool": "Bash", "input": {"command": "x".repeat(3001)}});
    assert_eq!(
        rig.ask(&long).await,
        Some(
            json!({"allow": false, "message": "Too long to show the owner. Put the code in a script file in your workspace and run that instead."})
        )
    );
    // a packages request without an installer
    let reply = rig
        .ask(&json!({"cmd": "packages", "run": t, "packages": ["vim"], "reason": "r"}))
        .await
        .unwrap();
    assert_eq!(
        reply,
        json!({"ok": false, "text": "System package installs aren't set up on this server; ask the owner."})
    );
    assert!(rig.owner.shown().is_empty());
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_socket_is_private_and_replaces_whatever_was_there() {
    let owner = FakeOwner::new();
    let dir = dir();
    let sock = dir.join("p.sock");
    std::fs::write(&sock, "a file that is in the way").unwrap();
    let broker = PermissionBroker::new(owner, sock.clone(), None, 600.0);
    let server = broker.bind().unwrap();
    let mode = std::fs::symlink_metadata(&sock)
        .unwrap()
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o700);
    assert_eq!(mode & 0o170_000, 0o140_000, "a socket");
    drop(server);
    // a second start over the stale socket
    let again = broker.bind().unwrap();
    drop(again);
    // a directory is no stale file
    let sub = dir.join("d");
    std::fs::create_dir(&sub).unwrap();
    let broker = PermissionBroker::new(FakeOwner::new(), sub, None, 600.0);
    assert!(broker.bind().is_err());
    let _ = std::fs::remove_dir_all(dir);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn three_open_requests_per_run_and_the_numbers_go_on() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let t = run.token().to_owned();
    let mut open = Vec::new();
    for n in 0..3 {
        let sock = rig.sock.clone();
        let req = permission(&t);
        open.push(tokio::spawn(async move {
            let mut s = UnixStream::connect(&sock).await.unwrap();
            s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
            read_reply(&mut s).await
        }));
        until(|| (rig.owner.shown().len() == n + 1).then_some(())).await;
    }
    // the fourth is refused at once, with a number of its own
    let reply = rig.ask(&permission(&t)).await.unwrap();
    assert_eq!(reply["allow"], false);
    assert!(
        reply["message"]
            .as_str()
            .unwrap()
            .starts_with("No answer from the owner")
    );
    assert_eq!(rig.owner.shown().len(), 3);
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("Allowed")
    );
    assert_eq!(open.remove(0).await.unwrap(), Some(json!({"allow": true})));
    // room again; this one is #5
    let sock = rig.sock.clone();
    let req = permission(&t);
    let fifth = tokio::spawn(async move {
        let mut s = UnixStream::connect(&sock).await.unwrap();
        s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
        read_reply(&mut s).await
    });
    let shown = until(|| rig.owner.shown().get(3).cloned()).await;
    assert!(
        shown
            .text
            .starts_with("\u{1f510} Ampi asks permission (#5, from the private chat)"),
        "{}",
        shown.text
    );
    drop(run);
    for t in open {
        assert!(t.await.unwrap().is_some());
    }
    assert!(fifth.await.unwrap().is_some());
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_topic_and_its_fallback_and_the_warning_for_groups() {
    // shown in the run's topic
    let rig = Rig::new(600.0, None).await;
    let topic = ConvKey::from_native(OWNER_CHAT, 7);
    let run = rig.broker.run("topic \"x\"", true, topic).unwrap();
    let sock = rig.sock.clone();
    let req = permission(run.token());
    let call = tokio::spawn(async move {
        let mut s = UnixStream::connect(&sock).await.unwrap();
        s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
        read_reply(&mut s).await
    });
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    assert_eq!(shown.to, topic);
    assert!(
        shown
            .text
            .starts_with("\u{1f510} Ampi asks permission (#1, from the topic \"x\")\n\n")
    );
    assert!(shown.text.ends_with(
        "\n\n\u{26a0}\u{fe0f} This task handles messages written by others; make sure this is something you actually want."
    ));
    // a tap from the topic's message (another thread of the owner's chat) is the owner's
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("Allowed")
    );
    assert_eq!(call.await.unwrap(), Some(json!({"allow": true})));
    rig.stop().await;

    // the topic is gone: the main conversation instead
    let rig = Rig::with_owner(FakeOwner::with(true, false), 600.0, None).await;
    let run = rig.broker.run("private chat", false, topic).unwrap();
    let sock = rig.sock.clone();
    let req = permission(run.token());
    let call = tokio::spawn(async move {
        let mut s = UnixStream::connect(&sock).await.unwrap();
        s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
        read_reply(&mut s).await
    });
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    assert_eq!(shown.to, main_conv());
    drop(run);
    call.await.unwrap();
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_request_that_cannot_be_shown_is_no_answer() {
    let rig = Rig::with_owner(FakeOwner::with(false, true), 600.0, None).await;
    let run = rig.run();
    let reply = rig.ask(&permission(run.token())).await.unwrap();
    assert_eq!(reply["allow"], false);
    assert!(
        reply["message"]
            .as_str()
            .unwrap()
            .starts_with("No answer from the owner")
    );
    assert!(rig.owner.edits().is_empty());
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn what_the_owner_sees_of_a_file_tool() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let sock = rig.sock.clone();
    let req = json!({"cmd": "permission", "run": run.token(), "tool": "Write",
        "input": {"file_path": "/w/x.txt", "content": "caf\u{e9}\n", "mode": 1.5}});
    let call = tokio::spawn(async move {
        let mut s = UnixStream::connect(&sock).await.unwrap();
        s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
        read_reply(&mut s).await
    });
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    assert!(
        shown.text.ends_with(
            "\n\nWrite the file /w/x.txt:\n\n{\n \"content\": \"caf\u{e9}\\n\",\n \"mode\": 1.5\n}"
        ),
        "{}",
        shown.text
    );
    drop(run);
    call.await.unwrap();
    rig.stop().await;
}

// --- the package installer (test_bridge_slice.py) ------------------------------------------------------------------------

/// A fake `ampi-pkg`: one scripted answer per request; `None` hangs up. Records what it was sent.
struct FakePkg {
    requests: Arc<Mutex<Vec<Value>>>,
    /// The request lines as received, byte for byte.
    raw: Arc<Mutex<Vec<String>>>,
}

impl FakePkg {
    fn start(
        path: &Path,
        script: impl Fn(&Value) -> Option<Value> + Send + Sync + 'static,
    ) -> FakePkg {
        let listener = UnixListener::bind(path).unwrap();
        let requests = Arc::new(Mutex::new(Vec::new()));
        let raw = Arc::new(Mutex::new(Vec::new()));
        let seen_raw = Arc::clone(&raw);
        let seen = Arc::clone(&requests);
        tokio::spawn(async move {
            loop {
                let Ok((s, _)) = listener.accept().await else {
                    return;
                };
                let mut r = BufReader::new(s);
                let mut line = String::new();
                r.read_line(&mut line).await.unwrap();
                let req: Value = serde_json::from_str(&line).unwrap();
                seen_raw.lock().unwrap().push(line.clone());
                let answer = script(&req);
                seen.lock().unwrap().push(req);
                if let Some(a) = answer {
                    r.get_mut()
                        .write_all(format!("{a}\n").as_bytes())
                        .await
                        .unwrap();
                }
                // dropped: closed
            }
        });
        FakePkg { requests, raw }
    }
}

async fn packages(rig: &Rig, token: &str, names: Value) -> Option<Value> {
    rig.ask(
        &json!({"cmd": "packages", "run": token, "packages": names, "reason": "to read a file"}),
    )
    .await
}

fn unreachable_text(path: &Path, what: &str) -> Value {
    json!({"ok": false, "text": format!(
        "The package installer isn't reachable (service at {} {what}); ask the owner to check ampi-pkg.", path.display())})
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_missing_refusing_or_forbidden_package_socket_names_the_python_exception() {
    let d = dir();
    // missing
    let missing = d.join("pkg.sock");
    let rig = Rig::new(600.0, Some(&missing)).await;
    let run = rig.run();
    let t = run.token().to_owned();
    assert_eq!(
        packages(&rig, &t, json!(["vim"])).await,
        Some(unreachable_text(
            &missing,
            "is not reachable (FileNotFoundError)"
        ))
    );
    // a socket file nobody listens at
    drop(std::os::unix::net::UnixListener::bind(&missing).unwrap());
    assert_eq!(
        packages(&rig, &t, json!(["vim"])).await,
        Some(unreachable_text(
            &missing,
            "is not reachable (ConnectionRefusedError)"
        ))
    );
    // one the bridge may not open
    std::fs::remove_file(&missing).unwrap();
    let _live = std::os::unix::net::UnixListener::bind(&missing).unwrap();
    std::fs::set_permissions(&missing, std::fs::Permissions::from_mode(0o000)).unwrap();
    if rustix::process::getuid().is_root() {
        eprintln!("root can connect to any socket: PermissionError not checked");
    } else {
        assert_eq!(
            packages(&rig, &t, json!(["vim"])).await,
            Some(unreachable_text(
                &missing,
                "is not reachable (PermissionError)"
            ))
        );
    }
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_package_socket_that_hangs_up_or_sends_rubbish_is_a_broken_reply() {
    let d = dir();
    let path = d.join("pkg.sock");
    let _pkg = FakePkg::start(&path, |req| match req["packages"][0].as_str() {
        Some("hangup") => None,
        Some("list") => Some(json!([1, 2])),
        _ => Some(json!({"ok": false, "error": "E: Unable to locate package nosuch"})),
    });
    let rig = Rig::new(600.0, Some(&path)).await;
    let run = rig.run();
    let t = run.token().to_owned();
    let broken = unreachable_text(&path, "sent a broken reply");
    assert_eq!(
        packages(&rig, &t, json!(["hangup"])).await,
        Some(broken.clone())
    );
    assert_eq!(packages(&rig, &t, json!(["list"])).await, Some(broken));
    assert_eq!(
        packages(&rig, &t, json!(["nosuch", "vim"])).await,
        Some(
            json!({"ok": false, "text": "apt can't install that: E: Unable to locate package nosuch"})
        )
    );
    assert_eq!(
        _pkg.requests.lock().unwrap().last().unwrap(),
        &json!({"cmd": "plan", "packages": ["nosuch", "vim"]})
    );
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn nothing_new_to_install_needs_no_question() {
    let d = dir();
    let path = d.join("pkg.sock");
    let _pkg = FakePkg::start(&path, |_| Some(json!({"ok": true, "new": []})));
    let rig = Rig::new(600.0, Some(&path)).await;
    let run = rig.run();
    assert_eq!(
        packages(&rig, run.token(), json!(["vim"])).await,
        Some(json!({"ok": true, "text": "Already installed; nothing to do."}))
    );
    assert!(rig.owner.shown().is_empty());
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_approved_install_goes_through_the_buttons() {
    let d = dir();
    let path = d.join("pkg.sock");
    let pkg = FakePkg::start(&path, |req| match req["cmd"].as_str() {
        Some("plan") => Some(json!({"ok": true, "new": ["vim", "vim-runtime", "libgpm2"]})),
        Some("install") => Some(json!({"ok": true})),
        _ => None,
    });
    let rig = Rig::new(600.0, Some(&path)).await;
    let run = rig.run();
    let t = run.token().to_owned();
    let call = {
        let sock = rig.sock.clone();
        tokio::spawn(async move {
            let req = json!({"cmd": "packages", "run": t, "packages": ["vim"], "reason": "to read a file"});
            let mut s = UnixStream::connect(&sock).await.unwrap();
            s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
            read_reply(&mut s).await
        })
    };
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    assert_eq!(
        shown.text,
        "\u{1f510} Ampi asks permission (#1, from the private chat)\n\nInstall Ubuntu packages (apt):\n\nvim\n\n\
         This also adds 2 other package(s): vim-runtime libgpm2\n\nWhy: to read a file"
    );
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("Allowed")
    );
    assert_eq!(
        call.await.unwrap(),
        Some(json!({"ok": true, "text": "Installed: vim"}))
    );
    let edits = rig.owner.edits();
    assert_eq!(edits.len(), 2);
    assert_eq!(
        edits[0].1,
        format!("{}\n\n\u{23f3} Installing\u{2026}", shown.text)
    );
    assert_eq!(edits[1].1, format!("{}\n\n\u{2705} Installed", shown.text));
    // only the final outcome is logged
    assert_eq!(
        rig.owner.seen.lock().unwrap().recorded,
        [edits[1].1.clone()]
    );
    let reqs = pkg.requests.lock().unwrap().clone();
    assert_eq!(
        reqs,
        [
            json!({"cmd": "plan", "packages": ["vim"]}),
            json!({"cmd": "install", "packages": ["vim"]})
        ]
    );
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rejected_or_failed_install() {
    let d = dir();
    let path = d.join("pkg.sock");
    let _pkg = FakePkg::start(&path, |req| {
        match (req["cmd"].as_str(), req["packages"][0].as_str()) {
            (Some("plan"), _) => Some(json!({"ok": true, "new": ["x"]})),
            (Some("install"), Some("fails")) => {
                Some(json!({"ok": false, "error": "E: dpkg was interrupted"}))
            }
            (Some("install"), Some("silent")) => Some(json!({"ok": false})),
            (Some("install"), Some("hangs-up")) => None,
            _ => None,
        }
    });
    let rig = Rig::new(600.0, Some(&path)).await;
    let run = rig.run();
    let t = run.token().to_owned();
    let sock = rig.sock.clone();
    let go = |name: &'static str| {
        let sock = sock.clone();
        let t = t.clone();
        tokio::spawn(async move {
            let req = json!({"cmd": "packages", "run": t, "packages": [name], "reason": ""});
            let mut s = UnixStream::connect(&sock).await.unwrap();
            s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
            read_reply(&mut s).await
        })
    };
    // rejected
    let call = go("fails");
    until(|| (rig.owner.shown().len() == 1).then_some(())).await;
    assert!(
        rig.owner.shown()[0]
            .text
            .ends_with("\n\nWhy: (no reason given)")
    );
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 1)).await.as_deref(),
        Some("Rejected")
    );
    assert_eq!(
        call.await.unwrap(),
        Some(json!({"ok": false, "text": "The owner didn't approve the install."}))
    );
    // approved, and the installer says no
    for (n, (name, text, outcome)) in [
        ("fails", "Install failed: E: dpkg was interrupted", "E: dpkg was interrupted"),
        ("silent", "Install failed: failed", ""),
        (
            "hangs-up",
            "Install failed: no answer from the installer (service at PATH sent a broken reply); check with `dpkg -l` whether it worked",
            "no answer from the installer (service at PATH sent a broken reply); check with `dpkg -l` whether it worked",
        ),
    ]
    .into_iter()
    .enumerate()
    {
        let call = go(name);
        until(|| (rig.owner.shown().len() == n + 2).then_some(())).await;
        assert_eq!(tap(&rig, &press_of(&rig.owner, n + 1, 0)).await.as_deref(), Some("Allowed"));
        let want = text.replace("PATH", &path.to_string_lossy());
        assert_eq!(call.await.unwrap(), Some(json!({"ok": false, "text": want})));
        let last = rig.owner.edits().last().unwrap().1.clone();
        let outcome = outcome.replace("PATH", &path.to_string_lossy());
        assert!(last.ends_with(&format!("\n\n\u{26a0}\u{fe0f} Install failed: {outcome}")), "{last}");
    }
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn no_answer_to_an_install_question() {
    let d = dir();
    let path = d.join("pkg.sock");
    let _pkg = FakePkg::start(&path, |_| Some(json!({"ok": true, "new": ["vim"]})));
    let rig = Rig::new(0.2, Some(&path)).await;
    let run = rig.run();
    assert_eq!(
        packages(&rig, run.token(), json!(["vim"])).await,
        Some(json!({"ok": false, "text": "No answer from the owner; nothing was installed."}))
    );
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_real_mcp_server_installs_packages() {
    let d = dir();
    let path = d.join("pkg.sock");
    let _pkg = FakePkg::start(&path, |req| match req["cmd"].as_str() {
        Some("plan") => Some(json!({"ok": true, "new": ["vim"]})),
        _ => Some(json!({"ok": true})),
    });
    let rig = Rig::new(600.0, Some(&path)).await;
    let run = rig.run();
    let mut mcp = Mcp::start(&rig.sock, run.token());
    let call = tokio::spawn(async move {
        let r = mcp
            .call(
                3,
                "install_system_packages",
                &json!({"packages": ["vim"], "reason": "r"}),
            )
            .await;
        (r, mcp)
    });
    until(|| rig.owner.shown().first().cloned()).await;
    assert_eq!(
        tap(&rig, &press_of(&rig.owner, 0, 0)).await.as_deref(),
        Some("Allowed")
    );
    let (result, mut mcp) = call.await.unwrap();
    assert_eq!(
        result,
        json!({"content": [{"type": "text", "text": "Installed: vim"}], "isError": false})
    );
    let _ = mcp.child.start_kill();
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_wire_is_pythons_json() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    // the reply bytes: `json.dumps` separators, ASCII only
    let mut s = rig.connect().await;
    let req = format!(
        "{{\"cmd\": \"mystery\", \"run\": \"{}\", \"x\": NaN, \"big\": 123456789012345678901234567890, \"s\": \"\\ud800\"}}\n",
        run.token()
    );
    s.write_all(req.as_bytes()).await.unwrap();
    let mut buf = Vec::new();
    s.read_to_end(&mut buf).await.unwrap();
    assert_eq!(buf, b"{\"allow\": false, \"error\": \"unknown request\"}\n");
    // a BOM, a request without its newline (end of stream), and a reply with non-ASCII text
    let mut s = rig.connect().await;
    let req = "\u{feff}{\"cmd\": \"permission\", \"run\": \"nope\"}".to_owned();
    s.write_all(req.as_bytes()).await.unwrap();
    s.shutdown().await.unwrap();
    let mut buf = Vec::new();
    s.read_to_end(&mut buf).await.unwrap();
    assert_eq!(
        String::from_utf8(buf).unwrap(),
        "{\"allow\": false, \"error\": \"This request doesn't come from a running task; ignored.\"}\n"
    );
    drop(run);
    rig.stop().await;
}

// --- review fixes (2c-fixc): shutdown, the press parse, logs, deep values, the installer's wire ----------------------------

/// The `log` records of this test binary, so that logger names and texts can be checked.
static LOGS: Mutex<Vec<(String, log::Level, String)>> = Mutex::new(Vec::new());

struct Capture;

impl log::Log for Capture {
    fn enabled(&self, _: &log::Metadata<'_>) -> bool {
        true
    }
    fn log(&self, r: &log::Record<'_>) {
        LOGS.lock()
            .unwrap()
            .push((r.target().to_owned(), r.level(), r.args().to_string()));
    }
    fn flush(&self) {}
}

fn capture_logs() {
    static ONCE: std::sync::Once = std::sync::Once::new();
    ONCE.call_once(|| {
        log::set_logger(&Capture).unwrap();
        log::set_max_level(log::LevelFilter::Trace);
    });
}

fn logged(text: &str) -> Vec<(String, log::Level, String)> {
    LOGS.lock()
        .unwrap()
        .iter()
        .filter(|(_, _, m)| m.contains(text))
        .cloned()
        .collect()
}

fn with_choice(mut press: ButtonPress, choice: &str) -> ButtonPress {
    press.choice = ChoiceId(choice.to_owned());
    press
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_stranger_is_logged_with_the_id_under_the_pythons_logger_name() {
    capture_logs();
    let rig = Rig::new(600.0, None).await;
    let stranger = |id: Option<&str>, n: u32| ButtonPress {
        id: PressId::from_native(format!("s{n}")),
        from_owner: false,
        from_id: id.map(str::to_owned),
        conv_kind: ConvKind::Direct,
        choice: ChoiceId("pm:1:abc:y".to_owned()),
        on: None,
        shown: None,
        edited: false,
    };
    assert_eq!(tap(&rig, &stranger(Some("424242"), 1)).await, None);
    assert_eq!(tap(&rig, &stranger(None, 2)).await, None);
    assert_eq!(
        logged("(id=424242)"),
        vec![(
            "assistant_bridge.permissions".to_owned(),
            log::Level::Warn,
            "permission button pressed by a stranger (id=424242); ignored".to_owned()
        )]
    );
    // a tap without a user id logs `None`, as Python's `%s` does
    assert_eq!(logged("stranger (id=None); ignored").len(), 1);
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_press_id_is_read_as_pythons_int_and_the_nonce_as_compare_digest() {
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    let shown = until(|| rig.owner.shown().first().cloned()).await;
    let nonce = nonce_of(&shown);
    let base = press_of(&rig.owner, 0, 0);
    let tap_as = |choice: String, n: usize| {
        let mut p = with_choice(base.clone(), &choice);
        p.id = PressId::from_native(format!("t{n}"));
        p
    };
    let answer = |n: usize| {
        let want = format!("t{n}");
        rig.owner
            .answers()
            .into_iter()
            .rev()
            .find(|(id, _)| *id == want)
            .map(|(_, t)| t)
    };
    let closed = Some(Some("This request is closed.".to_owned()));
    // valid integers that name no open request: "closed", whatever the text
    for (n, id) in ["-1", "99999999999999999999999999", "0", "-0", "7"]
        .into_iter()
        .enumerate()
    {
        let p = tap_as(format!("pm:{id}:{nonce}:y"), n);
        assert!(rig.broker.handle_press(&p).await.is_ok());
        assert_eq!(answer(n), closed, "{id}");
    }
    // not integers, or not four parts: no notice at all
    for (n, data) in [
        "pm:x:N:y",
        "pm::N:y",
        "pm:1_:N:y",
        "pm:1__0:N:y",
        "pm:1.0:N:y",
        "pm:1:N",
        "pm:1:N:y:z",
    ]
    .into_iter()
    .enumerate()
    {
        let n = n + 100;
        let p = tap_as(data.replace('N', &nonce), n);
        assert!(rig.broker.handle_press(&p).await.is_ok());
        assert_eq!(answer(n), Some(None), "{data}");
    }
    // a wrong nonce (ASCII): closed
    let p = tap_as(format!("pm:1:{}:y", "0".repeat(16)), 200);
    assert!(rig.broker.handle_press(&p).await.is_ok());
    assert_eq!(answer(200), closed);
    // a nonce with a non-ASCII character reaches compare_digest, which raises TypeError: the tap is answered with no
    // notice, the call fails, and the question stays open
    let p = tap_as("pm:1:\u{e9}:y".to_owned(), 201);
    let failed = rig.broker.handle_press(&p).await.unwrap_err();
    assert_eq!(
        failed.to_string(),
        "TypeError: comparing strings with non-ASCII characters is not supported"
    );
    assert_eq!(answer(201), Some(None));
    // the same text for a request that is not open: `p is None` short-circuits, so "closed" and no failure
    let p = tap_as("pm:2:\u{e9}:y".to_owned(), 202);
    assert!(rig.broker.handle_press(&p).await.is_ok());
    assert_eq!(answer(202), closed);
    assert!(rig.owner.edits().is_empty(), "the question is still open");
    // Python's int() takes padding, a sign, underscores and any decimal digits: Arabic-Indic one is request 1
    let p = tap_as(format!("pm: +\u{661} :{nonce}:y"), 203);
    assert!(rig.broker.handle_press(&p).await.is_ok());
    assert_eq!(answer(203), Some(Some("Allowed".to_owned())));
    let reply = read_reply(&mut s).await.unwrap();
    assert_eq!(reply, json!({"allow": true}));
    drop(run);
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stop_withdraws_what_is_open_closes_the_caller_without_a_reply_and_waits_for_the_clean_up()
{
    // The run is still registered when the socket is told to stop (the bridge did not end it first).
    let rig = Rig::new(600.0, None).await;
    let owner = rig.owner.clone();
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    let shown = until(|| owner.shown().first().cloned()).await;
    let began = std::time::Instant::now();
    rig.stop().await;
    assert!(
        began.elapsed() < Duration::from_secs(3),
        "stop waited for the owner"
    );
    // everything Python's cancelled handler does, done by the time `serve` has returned
    let want = format!("{}\n\n\u{23f9} Withdrawn (the task ended).", shown.text);
    assert_eq!(owner.recorded(), vec![want.clone()]);
    assert_eq!(
        owner.edits().into_iter().map(|e| e.1).collect::<Vec<_>>(),
        vec![want]
    );
    // the MCP side gets end of stream and nothing else
    assert!(read_reply(&mut s).await.is_none());
    drop(run);
    // ending the run afterwards does not write it again
    assert_eq!(owner.recorded().len(), 1);
    assert_eq!(owner.edits().len(), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stop_after_the_run_ended_adds_nothing_to_what_the_run_end_did() {
    // The order the bridge uses: the runs first (their guards are dropped, the question is withdrawn and the caller is
    // told), the socket after.
    let rig = Rig::new(600.0, None).await;
    let owner = rig.owner.clone();
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    let shown = until(|| owner.shown().first().cloned()).await;
    drop(run);
    let reply = read_reply(&mut s).await.unwrap();
    assert_eq!(reply["allow"], false);
    assert!(
        reply["message"]
            .as_str()
            .unwrap()
            .starts_with("No answer from the owner")
    );
    rig.stop().await;
    let want = format!("{}\n\n\u{23f9} Withdrawn (the task ended).", shown.text);
    assert_eq!(owner.recorded(), vec![want]);
    assert_eq!(owner.edits().len(), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stop_waits_for_the_clean_up_of_a_caller_that_had_gone_already() {
    let rig = Rig::new(600.0, None).await;
    let owner = rig.owner.clone();
    owner.edit_delay_ms.store(600, Ordering::SeqCst);
    let run = rig.run();
    let mut s = rig.connect().await;
    s.write_all(format!("{}\n", permission(run.token())).as_bytes())
        .await
        .unwrap();
    until(|| owner.shown().first().cloned()).await;
    s.shutdown().await.unwrap();
    // the log line is written first; the (slow) edit is still under way when stop comes
    until(|| Some(owner.recorded()).filter(|r| !r.is_empty())).await;
    assert!(owner.edits().is_empty());
    rig.stop().await;
    assert_eq!(owner.edits().len(), 1, "stop did not wait for the edit");
    drop(run);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_command_nested_5000_deep_is_too_long_to_show_as_in_python() {
    // Python: str() of the list is 10,000 characters, so "Too long"; a debug build must not overflow its stack
    let rig = Rig::new(600.0, None).await;
    let run = rig.run();
    let deep = format!("{}{}", "[".repeat(5000), "]".repeat(5000));
    let line = format!(
        "{{\"cmd\": \"permission\", \"run\": \"{}\", \"tool\": \"Bash\", \"input\": {{\"command\": {deep}}}}}\n",
        run.token()
    );
    let mut s = rig.connect().await;
    s.write_all(line.as_bytes()).await.unwrap();
    let reply = read_reply(&mut s).await.unwrap();
    assert_eq!(reply["allow"], false);
    assert!(
        reply["message"]
            .as_str()
            .unwrap()
            .starts_with("Too long to show the owner.")
    );
    assert!(rig.owner.shown().is_empty());
    drop(run);
    rig.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_requests_to_the_installer_are_json_dumps_bytes() {
    let d = dir();
    let path = d.join("pkg.sock");
    let pkg = FakePkg::start(&path, |req| {
        if req["cmd"] == "plan" {
            Some(json!({"ok": true, "new": ["vim", "vim-runtime"]}))
        } else {
            Some(json!({"ok": true}))
        }
    });
    let rig = Rig::new(600.0, Some(&path)).await;
    let owner = rig.owner.clone();
    let run = rig.run();
    let t = run.token().to_owned();
    let call = {
        let sock = rig.sock.clone();
        let req = json!({"cmd": "packages", "run": t, "packages": ["vim\n", "g++"], "reason": "r"});
        tokio::spawn(async move {
            let mut s = UnixStream::connect(&sock).await.unwrap();
            s.write_all(format!("{req}\n").as_bytes()).await.unwrap();
            read_reply(&mut s).await
        })
    };
    until(|| owner.shown().first().cloned()).await;
    rig.broker
        .handle_press(&press_of(&owner, 0, 0))
        .await
        .unwrap();
    let reply = call.await.unwrap().unwrap();
    assert_eq!(reply["ok"], true);
    // a Python `json.dumps(...) + "\n"`: `", "` and `": "`, escapes, order
    assert_eq!(
        *pkg.raw.lock().unwrap(),
        vec![
            "{\"cmd\": \"plan\", \"packages\": [\"vim\\n\", \"g++\"]}\n".to_owned(),
            "{\"cmd\": \"install\", \"packages\": [\"vim\\n\", \"g++\"]}\n".to_owned(),
        ]
    );
    drop(run);
    rig.stop().await;
    let _ = std::fs::remove_dir_all(d);
}
