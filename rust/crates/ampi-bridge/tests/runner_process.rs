//! The S2 cancel design (`docs/rust/stage2-bridge.md`): every way a run ends goes through one awaited stop (SIGTERM, 10 s,
//! SIGKILL, reap), and `on_exit` comes after the process is gone.
//!
//! Part one needs no child: a fake process under a paused clock. Part two runs the real runner against
//! `tests/fake_claude.py` with the system's `python3` (modes `term` and `stubborn`); it is skipped, loudly, if there is
//! none.
#![allow(
    clippy::unwrap_used,
    clippy::expect_used,
    clippy::indexing_slicing,
    clippy::too_many_lines
)]

use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use ampi_bridge::registry::Tag;
use ampi_bridge::runner::{
    BoxFuture, CancelToken, Env, Exit, HookError, Process, RunError, RunHooks, Runner, SpawnSpec,
    Spawner, Topic, Turn, clean_env, stop,
};
use tokio::sync::Notify;
use tokio::time::Instant;

// --- part one: a fake process, virtual time ------------------------------------------------------------------------

#[derive(Default)]
struct Counts {
    terms: AtomicUsize,
    kills: AtomicUsize,
    spawns: AtomicUsize,
}

struct Fake {
    counts: Arc<Counts>,
    /// Ignores SIGTERM: only a kill ends it.
    stubborn: bool,
    gone: bool,
    killed: Arc<AtomicBool>,
    wake: Arc<Notify>,
}

impl Fake {
    fn new(counts: &Arc<Counts>, stubborn: bool, gone: bool) -> Self {
        Self {
            counts: counts.clone(),
            stubborn,
            gone,
            killed: Arc::new(AtomicBool::new(false)),
            wake: Arc::new(Notify::new()),
        }
    }
}

impl Process for Fake {
    fn pid(&self) -> u32 {
        7
    }
    fn communicate<'a>(&'a mut self, _input: &'a [u8]) -> BoxFuture<'a, io::Result<Exit>> {
        Box::pin(std::future::pending())
    }
    fn try_wait(&mut self) -> io::Result<Option<i32>> {
        Ok(None)
    }
    fn terminate(&mut self) -> io::Result<bool> {
        self.counts.terms.fetch_add(1, Ordering::SeqCst);
        Ok(!self.gone)
    }
    fn kill(&mut self) {
        self.counts.kills.fetch_add(1, Ordering::SeqCst);
        self.killed.store(true, Ordering::SeqCst);
        self.wake.notify_one();
    }
    fn wait(&mut self) -> BoxFuture<'_, ()> {
        Box::pin(async move {
            while self.stubborn && !self.killed.load(Ordering::SeqCst) {
                self.wake.notified().await;
            }
        })
    }
}

#[tokio::test(start_paused = true)]
async fn a_process_that_ignores_sigterm_is_killed_after_exactly_ten_seconds() {
    let counts = Arc::new(Counts::default());
    let mut p = Fake::new(&counts, true, false);
    let t = Instant::now();
    stop(&mut p).await;
    assert_eq!(t.elapsed(), Duration::from_secs(10));
    assert_eq!(
        (
            counts.terms.load(Ordering::SeqCst),
            counts.kills.load(Ordering::SeqCst)
        ),
        (1, 1)
    );
}

#[tokio::test(start_paused = true)]
async fn a_process_that_leaves_on_sigterm_is_not_killed() {
    let counts = Arc::new(Counts::default());
    let mut p = Fake::new(&counts, false, false);
    let t = Instant::now();
    stop(&mut p).await;
    assert!(t.elapsed() < Duration::from_secs(1));
    assert_eq!(
        (
            counts.terms.load(Ordering::SeqCst),
            counts.kills.load(Ordering::SeqCst)
        ),
        (1, 0)
    );
}

#[tokio::test(start_paused = true)]
async fn a_process_that_is_already_gone_is_left_alone() {
    let counts = Arc::new(Counts::default());
    let mut p = Fake::new(&counts, true, true);
    stop(&mut p).await;
    assert_eq!(
        (
            counts.terms.load(Ordering::SeqCst),
            counts.kills.load(Ordering::SeqCst)
        ),
        (1, 0)
    );
}

struct OneProcess {
    counts: Arc<Counts>,
    stubborn: bool,
}

impl Spawner for OneProcess {
    fn spawn(&self, _spec: &SpawnSpec) -> io::Result<Box<dyn Process>> {
        self.counts.spawns.fetch_add(1, Ordering::SeqCst);
        Ok(Box::new(Fake::new(&self.counts, self.stubborn, false)))
    }
}

/// `on_spawn` that never answers; `on_exit` that notes when it ran and whether the stop had finished.
struct Hooks {
    counts: Arc<Counts>,
    spawn_hangs: bool,
    exit_after_kills: Mutex<Vec<usize>>,
}

impl RunHooks for Hooks {
    fn on_spawn<'a>(
        &'a self,
        _pid: u32,
        _origin: &'a str,
        _tag: &'a Tag,
        _topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>> {
        Box::pin(async move {
            if self.spawn_hangs {
                std::future::pending::<()>().await;
            }
            Ok(())
        })
    }
    fn on_exit(&self, _pid: u32) -> BoxFuture<'_, Result<(), HookError>> {
        Box::pin(async move {
            self.exit_after_kills
                .lock()
                .unwrap()
                .push(self.counts.kills.load(Ordering::SeqCst));
            Ok(())
        })
    }
}

fn runner(counts: &Arc<Counts>, stubborn: bool, hooks: Option<Arc<Hooks>>, timeout: f64) -> Runner {
    let r = Runner::new(&["claude".to_owned()], timeout, 2, Some(Env::new()), None).with_spawner(
        Arc::new(OneProcess {
            counts: counts.clone(),
            stubborn,
        }),
    );
    match hooks {
        Some(h) => r.with_hooks(h),
        None => r,
    }
}

#[tokio::test(start_paused = true)]
async fn the_timeout_stops_the_child_and_on_exit_comes_after_the_kill() {
    let counts = Arc::new(Counts::default());
    let hooks = Arc::new(Hooks {
        counts: counts.clone(),
        spawn_hangs: false,
        exit_after_kills: Mutex::default(),
    });
    let r = runner(&counts, true, Some(hooks.clone()), 5.0);
    let t = Instant::now();
    let res = r
        .run_turn(&Turn::new("p", "/", "s"), &CancelToken::new())
        .await
        .unwrap();
    assert!(res.timed_out && res.error.as_deref() == Some("stopped after 5 s"));
    assert_eq!(t.elapsed(), Duration::from_secs(15)); // 5 s of work, then SIGTERM and 10 s of patience
    assert_eq!(counts.terms.load(Ordering::SeqCst), 1);
    assert_eq!(*hooks.exit_after_kills.lock().unwrap(), vec![1]); // on_exit ran once, after the kill
}

#[tokio::test(start_paused = true)]
async fn a_cancel_stops_the_child_the_same_way_and_never_drops_it() {
    let counts = Arc::new(Counts::default());
    let hooks = Arc::new(Hooks {
        counts: counts.clone(),
        spawn_hangs: false,
        exit_after_kills: Mutex::default(),
    });
    let r = Arc::new(runner(&counts, true, Some(hooks.clone()), 900.0));
    let cancel = CancelToken::new();
    let run = {
        let (r, cancel) = (r.clone(), cancel.clone());
        tokio::spawn(async move { r.run_turn(&Turn::new("p", "/", "s"), &cancel).await })
    };
    tokio::time::sleep(Duration::from_secs(3)).await;
    let t = Instant::now();
    cancel.cancel();
    let res = run.await.unwrap();
    assert!(matches!(res, Err(RunError::Cancelled)));
    assert_eq!(t.elapsed(), Duration::from_secs(10));
    assert_eq!(
        (
            counts.terms.load(Ordering::SeqCst),
            counts.kills.load(Ordering::SeqCst)
        ),
        (1, 1)
    );
    assert_eq!(*hooks.exit_after_kills.lock().unwrap(), vec![1]);
}

#[tokio::test(start_paused = true)]
async fn a_cancel_while_on_spawn_waits_still_stops_the_child_and_runs_on_exit() {
    let counts = Arc::new(Counts::default());
    let hooks = Arc::new(Hooks {
        counts: counts.clone(),
        spawn_hangs: true,
        exit_after_kills: Mutex::default(),
    });
    let r = Arc::new(runner(&counts, false, Some(hooks.clone()), 900.0));
    let cancel = CancelToken::new();
    let run = {
        let (r, cancel) = (r.clone(), cancel.clone());
        tokio::spawn(async move { r.run_turn(&Turn::new("p", "/", "s"), &cancel).await })
    };
    tokio::time::sleep(Duration::from_secs(1)).await;
    cancel.cancel();
    assert!(matches!(run.await.unwrap(), Err(RunError::Cancelled)));
    assert_eq!(counts.terms.load(Ordering::SeqCst), 1);
    assert_eq!(hooks.exit_after_kills.lock().unwrap().len(), 1);
}

#[tokio::test(start_paused = true)]
async fn a_token_cancelled_before_the_run_spawns_nothing() {
    let counts = Arc::new(Counts::default());
    let r = runner(&counts, false, None, 900.0);
    let cancel = CancelToken::new();
    cancel.cancel();
    assert!(matches!(
        r.run_turn(&Turn::new("p", "/", "s"), &cancel).await,
        Err(RunError::Cancelled)
    ));
    assert_eq!(counts.spawns.load(Ordering::SeqCst), 0);
}

// --- part two: the real runner against tests/fake_claude.py ---------------------------------------------------------

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..")
}

/// An interpreter that can run `tests/fake_claude.py` (it needs Python 3.9 or newer: the system's `python3` of an old
/// server may be too old). `AMPI_TEST_PYTHON` names one; otherwise the first of `python3.12` ... `python3`.
fn python() -> Option<String> {
    let mut candidates: Vec<String> = std::env::var("AMPI_TEST_PYTHON").into_iter().collect();
    candidates.extend(
        [
            "python3.12",
            "python3.11",
            "python3.10",
            "python3.9",
            "python3",
        ]
        .map(str::to_owned),
    );
    candidates.into_iter().find(|c| {
        std::process::Command::new(c)
            .args(["-c", "import sys; sys.exit(sys.version_info < (3, 9))"])
            .output()
            .is_ok_and(|o| o.status.success())
    })
}

fn scratch(tag: &str) -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-runner-{tag}-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(&p).unwrap();
    p
}

/// What the hooks saw: `(event, pid, process_still_in_proc_at_that_moment, claude_had_read_its_prompt)`.
struct Seen {
    log: PathBuf,
    events: Mutex<Vec<(&'static str, u32, bool, bool)>>,
    slow_spawn: bool,
}

impl RunHooks for Seen {
    fn on_spawn<'a>(
        &'a self,
        pid: u32,
        _origin: &'a str,
        _tag: &'a Tag,
        _topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>> {
        Box::pin(async move {
            if self.slow_spawn {
                // long enough for python to start, and to read the prompt, if the runner had written it already
                tokio::time::sleep(Duration::from_millis(1500)).await;
            }
            let read = self.log.exists(); // the main log line is written after the prompt is read
            self.events.lock().unwrap().push((
                "on_spawn",
                pid,
                Path::new(&format!("/proc/{pid}")).exists(),
                read,
            ));
            Ok(())
        })
    }
    fn on_exit(&self, pid: u32) -> BoxFuture<'_, Result<(), HookError>> {
        Box::pin(async move {
            let alive = Path::new(&format!("/proc/{pid}")).exists();
            self.events
                .lock()
                .unwrap()
                .push(("on_exit", pid, alive, self.log.exists()));
            Ok(())
        })
    }
}

struct Rig {
    runner: Arc<Runner>,
    seen: Arc<Seen>,
    log: PathBuf,
    cwd: PathBuf,
}

fn rig(python: &str, tag: &str, timeout: f64, slow_spawn: bool) -> Rig {
    let dir = scratch(tag);
    let log = dir.join("claude.log");
    let seen = Arc::new(Seen {
        log: log.clone(),
        events: Mutex::default(),
        slow_spawn,
    });
    let script = repo().join("tests/fake_claude.py").canonicalize().unwrap();
    let command = vec![python.to_owned(), script.to_str().unwrap().to_owned()];
    let runner = Runner::new(
        &command,
        timeout,
        2,
        Some(clean_env(std::env::vars_os(), &[] as &[&str])),
        None,
    )
    .with_hooks(seen.clone());
    Rig {
        runner: Arc::new(runner),
        seen,
        log,
        cwd: dir,
    }
}

impl Rig {
    fn turn(&self, mode: &str) -> Turn {
        let mut t = Turn::new(
            "a long task",
            &self.cwd,
            "11111111-2222-3333-4444-555555555555",
        );
        t.extra_env = Vec::from([
            ("FAKE_CLAUDE_MODE".to_owned(), mode.to_owned()),
            (
                "FAKE_CLAUDE_LOG".to_owned(),
                self.log.to_str().unwrap().to_owned(),
            ),
        ]);
        t
    }

    /// The pid claude wrote when it started (its TERM handler is installed by then).
    async fn started(&self) -> u32 {
        let file = PathBuf::from(format!("{}.started", self.log.display()));
        for _ in 0..300 {
            if let Ok(text) = std::fs::read_to_string(&file)
                && let Some(line) = text.lines().next()
                && let Ok(v) = serde_json::from_str::<serde_json::Value>(line)
            {
                return u32::try_from(v["started"].as_u64().unwrap()).unwrap();
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        panic!("claude never started");
    }

    fn signals(&self) -> Vec<serde_json::Value> {
        std::fs::read_to_string(format!("{}.signals", self.log.display()))
            .unwrap_or_default()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }
}

fn gone(pid: u32) -> bool {
    !Path::new(&format!("/proc/{pid}")).exists()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cancel_sends_term_first_reaps_the_child_and_unregisters_after_it_is_gone() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer) to run tests/fake_claude.py");
        return;
    };
    let rig = rig(&py, "cancel", 900.0, false);
    let cancel = CancelToken::new();
    let run = {
        let (runner, turn, cancel) = (rig.runner.clone(), rig.turn("term"), cancel.clone());
        tokio::spawn(async move { runner.run_turn(&turn, &cancel).await })
    };
    let pid = rig.started().await;
    cancel.cancel();
    assert!(matches!(run.await.unwrap(), Err(RunError::Cancelled)));
    assert_eq!(
        rig.signals(),
        vec![serde_json::json!({"signal": "TERM", "pid": pid})]
    );
    assert!(gone(pid), "the child was not reaped");
    let events = rig.seen.events.lock().unwrap().clone();
    assert_eq!(
        events.iter().map(|e| (e.0, e.1)).collect::<Vec<_>>(),
        vec![("on_spawn", pid), ("on_exit", pid)]
    );
    assert!(!events[1].2, "on_exit ran while the process still existed");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_timeout_sends_term_first_reaps_the_child_and_unregisters_after_it_is_gone() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer) to run tests/fake_claude.py");
        return;
    };
    let rig = rig(&py, "timeout", 2.0, false);
    let res = rig
        .runner
        .run_turn(&rig.turn("term"), &CancelToken::new())
        .await
        .unwrap();
    assert!(res.timed_out);
    assert_eq!(res.error.as_deref(), Some("stopped after 2 s"));
    let pid = rig.started().await;
    assert_eq!(
        rig.signals(),
        vec![serde_json::json!({"signal": "TERM", "pid": pid})]
    );
    assert!(gone(pid));
    let events = rig.seen.events.lock().unwrap().clone();
    assert_eq!(
        events.iter().map(|e| (e.0, e.1)).collect::<Vec<_>>(),
        vec![("on_spawn", pid), ("on_exit", pid)]
    );
    assert!(!events[1].2);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_that_ignores_sigterm_is_killed_after_ten_seconds_and_unregistered_after_that() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer) to run tests/fake_claude.py");
        return;
    };
    let rig = rig(&py, "stubborn", 900.0, false);
    let cancel = CancelToken::new();
    let run = {
        let (runner, turn, cancel) = (rig.runner.clone(), rig.turn("stubborn"), cancel.clone());
        tokio::spawn(async move { runner.run_turn(&turn, &cancel).await })
    };
    let pid = rig.started().await;
    let began = std::time::Instant::now();
    cancel.cancel();
    // SIGTERM arrives, the child keeps running, nothing is unregistered yet
    for _ in 0..100 {
        if !rig.signals().is_empty() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    assert_eq!(rig.signals().len(), 1);
    assert!(!gone(pid));
    assert_eq!(
        rig.seen.events.lock().unwrap().len(),
        1,
        "unregistered before the child was gone"
    );
    assert!(matches!(run.await.unwrap(), Err(RunError::Cancelled)));
    assert!(
        began.elapsed() >= Duration::from_millis(9900),
        "killed after {:?}",
        began.elapsed()
    );
    assert!(gone(pid));
    assert_eq!(
        rig.signals(),
        vec![serde_json::json!({"signal": "TERM", "pid": pid})]
    ); // SIGKILL leaves no mark
    let events = rig.seen.events.lock().unwrap().clone();
    assert_eq!(
        events.iter().map(|e| e.0).collect::<Vec<_>>(),
        vec!["on_spawn", "on_exit"]
    );
    assert!(!events[1].2);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn on_spawn_is_awaited_before_the_prompt_is_written() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer) to run tests/fake_claude.py");
        return;
    };
    let rig = rig(&py, "order", 60.0, true);
    let mut turn = rig.turn("echo");
    turn.origin = Some("group:clip".to_owned());
    let res = rig
        .runner
        .run_turn(&turn, &CancelToken::new())
        .await
        .unwrap();
    assert!(res.ok, "{res:?}");
    assert_eq!(res.text, "echo: a long task");
    let events = rig.seen.events.lock().unwrap().clone();
    // python had started (1.5 s) but had not read its prompt when on_spawn returned: the log line comes after the read
    assert_eq!(events[0].0, "on_spawn");
    assert!(events[0].2, "the process did not exist at on_spawn");
    assert!(
        !events[0].3,
        "the prompt was written before on_spawn returned"
    );
    assert_eq!(events[1].0, "on_exit");
    assert!(events[1].3 && !events[1].2);
    // the environment: the origin, and none of the billing variables
    let line: serde_json::Value = serde_json::from_str(
        std::fs::read_to_string(&rig.log)
            .unwrap()
            .lines()
            .next()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(line["origin"], "group:clip");
    assert_eq!(line["env_has_api_key"], false);
    assert_eq!(line["prompt"], "a long task");
}

#[tokio::test(start_paused = true)]
async fn the_largest_timeout_and_concurrency_do_not_panic() {
    let counts = Arc::new(Counts::default());
    let r = Arc::new(
        Runner::new(
            &["claude".to_owned()],
            u64::MAX as f64,
            u64::MAX as usize,
            Some(Env::new()),
            None,
        )
        .with_spawner(Arc::new(OneProcess {
            counts: counts.clone(),
            stubborn: false,
        })),
    );
    let cancel = CancelToken::new();
    let run = {
        let (r, cancel) = (r.clone(), cancel.clone());
        tokio::spawn(async move { r.run_turn(&Turn::new("p", "/", "s"), &cancel).await })
    };
    tokio::time::sleep(Duration::from_secs(3600)).await;
    assert_eq!(counts.spawns.load(Ordering::SeqCst), 1); // still running: the timeout did not fire
    cancel.cancel();
    assert!(matches!(run.await.unwrap(), Err(RunError::Cancelled)));
}

// --- the pipes stay open while the child handles SIGTERM (design S2, review B1) --------------------------------------

/// Traps TERM and answers it with 100 KB on stdout and 1 KB on stderr, then tells what happened to a file. Under Python
/// the pipe transports outlive the cancelled `communicate`, so both writes work.
const TERM_WRITER: &str = r#"
import os, signal, sys, time
def on_term(*_):
    try:
        sys.stdout.write("x" * 100000); sys.stdout.flush()
        r = "stdout ok"
    except BaseException as e:
        r = type(e).__name__
    try:
        sys.stderr.write("y" * 1000); sys.stderr.flush()
        r += ", stderr ok"
    except BaseException as e:
        r += ", stderr " + type(e).__name__
    with open(os.environ["MARK"], "w") as f:
        f.write(r)
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
open(os.environ["READY"], "w").write("1")
sys.stdin.read()
time.sleep(60)
"#;

struct PipeRig {
    runner: Arc<Runner>,
    turn: Turn,
    mark: PathBuf,
    ready: PathBuf,
}

fn pipe_rig(python: &str, tag: &str, timeout: f64) -> PipeRig {
    let dir = scratch(tag);
    let (mark, ready) = (dir.join("mark"), dir.join("ready"));
    let command = vec![python.to_owned(), "-c".to_owned(), TERM_WRITER.to_owned()];
    let runner = Runner::new(
        &command,
        timeout,
        2,
        Some(clean_env(std::env::vars_os(), &[] as &[&str])),
        None,
    );
    let mut turn = Turn::new("a prompt", &dir, "11111111-2222-3333-4444-555555555555");
    turn.extra_env = vec![
        ("MARK".to_owned(), mark.to_str().unwrap().to_owned()),
        ("READY".to_owned(), ready.to_str().unwrap().to_owned()),
    ];
    PipeRig {
        runner: Arc::new(runner),
        turn,
        mark,
        ready,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cancelled_child_can_still_write_to_its_pipes_while_it_handles_sigterm() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer)");
        return;
    };
    let rig = pipe_rig(&py, "pipes-cancel", 900.0);
    let cancel = CancelToken::new();
    let run = {
        let (runner, turn, cancel) = (rig.runner.clone(), rig.turn.clone(), cancel.clone());
        tokio::spawn(async move { runner.run_turn(&turn, &cancel).await })
    };
    for _ in 0..200 {
        if rig.ready.exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    assert!(rig.ready.exists(), "the child never started");
    cancel.cancel();
    assert!(matches!(run.await.unwrap(), Err(RunError::Cancelled)));
    assert_eq!(
        std::fs::read_to_string(&rig.mark).unwrap(),
        "stdout ok, stderr ok"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_timed_out_child_can_still_write_to_its_pipes_while_it_handles_sigterm() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer)");
        return;
    };
    let rig = pipe_rig(&py, "pipes-timeout", 4.0);
    let res = rig
        .runner
        .run_turn(&rig.turn, &CancelToken::new())
        .await
        .unwrap();
    assert!(res.timed_out);
    assert_eq!(
        std::fs::read_to_string(&rig.mark).unwrap(),
        "stdout ok, stderr ok"
    );
}

// --- the child's environment is in Python's order (review item 6) ----------------------------------------------------

const DUMP_ENVIRON: &str = r#"
import os
raw = open("/proc/self/environ", "rb").read().split(b"\0")
with open(os.environ["DUMP"], "w") as f:
    f.write("\n".join(x.decode() for x in raw if x))
"#;

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_child_gets_the_variables_and_values_python_would_give() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer)");
        return;
    };
    let dir = scratch("environ-order");
    let dump = dir.join("dump");
    let path = std::env::var_os("PATH").unwrap();
    // names that are not in sorted order, `PATH` in the middle (the program is found through it)
    let mut env = Env::new();
    env.insert("ZED", "1");
    env.insert("PATH", path.clone());
    env.insert("ALPHA", "2");
    env.insert("AMPI_ORIGIN", "old");
    env.insert("MID", "3");
    let command = vec![py.clone(), "-c".to_owned(), DUMP_ENVIRON.to_owned()];
    let runner = Runner::new(&command, 60.0, 2, Some(env), None);
    let mut turn = Turn::new("p", &dir, "11111111-2222-3333-4444-555555555555");
    turn.extra_env = vec![
        ("NEW_B".to_owned(), "b".to_owned()),
        ("ALPHA".to_owned(), "two".to_owned()),
        ("DUMP".to_owned(), dump.to_str().unwrap().to_owned()),
        ("A_LAST".to_owned(), "z".to_owned()),
    ];
    turn.origin = Some("group:clip".to_owned());
    let res = runner.run_turn(&turn, &CancelToken::new()).await.unwrap();
    let _ = res; // the output is not claude's JSON; only the dump matters
    // the set with values; the order is std's (sorted), a documented deviation
    let mut got: Vec<String> = std::fs::read_to_string(&dump)
        .unwrap()
        .lines()
        .map(str::to_owned)
        .collect();
    got.sort();
    let mut want: Vec<String> = vec![
        "ZED=1".to_owned(),
        format!("PATH={}", path.to_str().unwrap()),
        "ALPHA=two".to_owned(),
        // an existing AMPI_ORIGIN takes the run's value
        "AMPI_ORIGIN=group:clip".to_owned(),
        "MID=3".to_owned(),
        "NEW_B=b".to_owned(),
        format!("DUMP={}", dump.to_str().unwrap()),
        "A_LAST=z".to_owned(),
    ];
    want.sort();
    assert_eq!(got, want);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_program_that_is_not_there_is_the_spawn_error_python_raises() {
    let mut env = Env::new();
    env.insert("ZED", "1");
    env.insert("PATH", "/nonexistent-dir");
    env.insert("ALPHA", "2");
    let runner = Runner::new(&["no-such-claude".to_owned()], 60.0, 2, Some(env), None);
    let turn = Turn::new("p", "/", "11111111-2222-3333-4444-555555555555");
    match runner.run_turn(&turn, &CancelToken::new()).await {
        Err(RunError::Spawn(e)) => assert_eq!(e.raw_os_error(), Some(2)),
        other => panic!("{other:?}"),
    }
}

// --- the pipes are read from the spawn on (Python attaches its stream readers in create_subprocess_exec) ----------------

/// An `on_spawn` that waits (up to 15 s) for a file the child writes, so that the child runs before `communicate`.
struct WaitFor(PathBuf);

impl RunHooks for WaitFor {
    fn on_spawn<'a>(
        &'a self,
        _pid: u32,
        _origin: &'a str,
        _tag: &'a Tag,
        _topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>> {
        Box::pin(async move {
            for _ in 0..300 {
                if self.0.exists() {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            Ok(())
        })
    }
    fn on_exit(&self, _pid: u32) -> BoxFuture<'_, Result<(), HookError>> {
        Box::pin(async { Ok(()) })
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_that_writes_before_communicate_starts_is_not_blocked() {
    let Some(py) = python() else {
        eprintln!("SKIPPED: no python3 (3.9 or newer)");
        return;
    };
    let dir = scratch("early-reader");
    let done = dir.join("done");
    let script = format!(
        "import sys, time\nsys.stdout.write('x' * 300000); sys.stdout.flush()\nsys.stderr.write('y' * 300000); sys.stderr.flush()\nopen({:?}, 'w').write('1')\nsys.stdin.read()\n",
        done.to_str().unwrap()
    );
    let runner = Runner::new(
        &[py, "-c".to_owned(), script],
        60.0,
        2,
        Some(clean_env(std::env::vars_os(), &[] as &[&str])),
        None,
    )
    .with_hooks(Arc::new(WaitFor(done.clone())));
    let turn = Turn::new("p", &dir, "11111111-2222-3333-4444-555555555555");
    let began = std::time::Instant::now();
    let res = runner.run_turn(&turn, &CancelToken::new()).await.unwrap();
    // the child finished writing (so it was read) before the 15 s wait ran out, and the run ended on its own
    assert!(done.exists());
    assert!(
        began.elapsed() < Duration::from_secs(10),
        "{:?}",
        began.elapsed()
    );
    assert!(!res.timed_out);
    // (what it wrote is not claude's JSON: the error is the tail of stderr)
    assert!(res.error.unwrap().ends_with('y'));
}
