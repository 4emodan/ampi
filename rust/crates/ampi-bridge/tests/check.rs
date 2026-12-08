//! `--check`: the lines it prints and its exit status, against a scripted Telegram and a fake `claude`.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::collections::HashMap;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use ampi_bridge::check::{self, Version};
use ampi_bridge::config::{LoadEnv, load_config};
use ampi_bridge::pathlib::Host;
use channel_telegram::api::testing::ScriptedHttp;
use channel_telegram::api::{ManualClock, NetworkKind};
use serde_json::json;

fn dir() -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let p = std::env::temp_dir().join(format!(
        "ampi-check-rs-{}-{}",
        std::process::id(),
        N.fetch_add(1, Ordering::SeqCst)
    ));
    std::fs::create_dir_all(p.join("home")).unwrap();
    p.canonicalize().unwrap()
}

fn script(dir: &Path, name: &str, body: &str) -> String {
    let p = dir.join(name);
    std::fs::write(&p, format!("#!/bin/sh\n{body}\n")).unwrap();
    std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o755)).unwrap();
    p.to_string_lossy().into_owned()
}

fn config(root: &Path, claude: &str, with_claude_md: bool) -> ampi_bridge::config::Config {
    let ws = root.join("ws");
    std::fs::create_dir_all(&ws).unwrap();
    if with_claude_md {
        std::fs::write(ws.join("CLAUDE.md"), "x").unwrap();
    }
    let toml = format!(
        "claude_command = [{claude:?}]\n[[profiles]]\nname = \"main\"\nbot_token_env = \"MAIN_BOT_TOKEN\"\nowner_ids = [1]\nworkspace = {:?}\n",
        ws.to_string_lossy()
    );
    let path = root.join("config.toml");
    std::fs::write(&path, toml).unwrap();
    let env = LoadEnv {
        vars: HashMap::from([("MAIN_BOT_TOKEN".to_owned(), "111:SECRET-TOKEN".to_owned())]),
        host: Host {
            home: Some(root.join("home").to_string_lossy().into_owned()),
            cwd: root.to_path_buf(),
            passwd: "/etc/passwd".into(),
            uid: 0,
        },
    };
    load_config(&path.to_string_lossy(), &env).unwrap_or_else(|_| panic!("config"))
}

fn run(
    cfg: &ampi_bridge::config::Config,
    http: &Arc<ScriptedHttp>,
    timeout: Duration,
) -> (i32, String) {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()
        .unwrap();
    let mut out = Vec::new();
    let code = rt
        .block_on(check::run(
            cfg,
            &mut out,
            http.clone(),
            Arc::new(ManualClock::new()),
            timeout,
        ))
        .unwrap_or_else(|c| panic!("crash {c:?}"));
    (code, String::from_utf8(out).unwrap())
}

#[test]
fn everything_fine() {
    let root = dir();
    let claude = script(&root, "claude", "echo '2.1.0 (Claude Code)'");
    let cfg = config(&root, &claude, true);
    let http = Arc::new(ScriptedHttp::new());
    http.ok(json!({"id": 1, "username": "ampi_bot"}));
    let (code, out) = run(&cfg, &http, Duration::from_secs(60));
    assert_eq!(code, 0);
    assert_eq!(
        out,
        format!(
            "claude CLI: 2.1.0 (Claude Code)\nprofile main: bot @ampi_bot, workspace {}\nOK\n",
            root.join("ws").display()
        )
    );
    assert!(!out.contains("SECRET"));
}

#[test]
fn a_missing_claude_md_is_a_note_not_a_failure() {
    let root = dir();
    let claude = script(&root, "claude", "echo v");
    let cfg = config(&root, &claude, false);
    let http = Arc::new(ScriptedHttp::new());
    http.ok(json!({"username": "b"}));
    let (code, out) = run(&cfg, &http, Duration::from_secs(60));
    assert_eq!(code, 0);
    assert!(
        out.ends_with("profile main: note: no CLAUDE.md in workspace (persona/instructions)\nOK\n"),
        "{out}"
    );
}

#[test]
fn a_getme_without_a_username_says_none() {
    let root = dir();
    let claude = script(&root, "claude", "echo v");
    let cfg = config(&root, &claude, true);
    let http = Arc::new(ScriptedHttp::new());
    http.ok(json!({"id": 5}));
    let (_, out) = run(&cfg, &http, Duration::from_secs(60));
    assert!(out.contains("bot @None, workspace"), "{out}");
}

#[test]
fn claude_failing_prints_its_stderr_and_fails() {
    let root = dir();
    let claude = script(&root, "claude", "echo 'broken install ' >&2\nexit 3");
    let cfg = config(&root, &claude, true);
    let http = Arc::new(ScriptedHttp::new());
    http.ok(json!({"username": "b"}));
    let (code, out) = run(&cfg, &http, Duration::from_secs(60));
    assert_eq!(code, 1);
    assert!(
        out.starts_with("claude CLI: failed (broken install)\n") && out.ends_with("FAILED\n"),
        "{out}"
    );
}

#[test]
fn claude_not_runnable() {
    let root = dir();
    let missing = root.join("nope").to_string_lossy().into_owned();
    let cfg = config(&root, &missing, true);
    let http = Arc::new(ScriptedHttp::new());
    http.ok(json!({"username": "b"}));
    let (code, out) = run(&cfg, &http, Duration::from_secs(60));
    assert_eq!(code, 1);
    assert!(
        out.starts_with(&format!(
            "claude CLI: not runnable ([Errno 2] No such file or directory: '{missing}')\n"
        )),
        "{out}"
    );
}

#[test]
fn claude_timing_out_is_killed() {
    let root = dir();
    let claude = script(&root, "claude", "sleep 30");
    let cfg = config(&root, &claude, true);
    let started = std::time::Instant::now();
    match check::claude_version(&cfg.claude_command, Duration::from_secs(1)).unwrap() {
        Version::NotRunnable(m) => assert_eq!(
            m,
            format!("Command '['{claude}', '--version']' timed out after 1 seconds")
        ),
        other => panic!("{other:?}"),
    }
    assert!(started.elapsed() < Duration::from_secs(10));
}

#[test]
fn a_telegram_error_and_a_network_error_name_themselves_and_never_the_token() {
    let root = dir();
    let claude = script(&root, "claude", "echo v");
    let cfg = config(&root, &claude, true);
    let http = Arc::new(ScriptedHttp::new());
    http.error(401, "Unauthorized");
    let (code, out) = run(&cfg, &http, Duration::from_secs(60));
    assert_eq!(code, 1);
    assert!(
        out.contains("profile main: Telegram error: getMe: Unauthorized\n"),
        "{out}"
    );

    let http = Arc::new(ScriptedHttp::new());
    for _ in 0..8 {
        http.fail(NetworkKind::Connect);
    }
    let (code, out) = run(&cfg, &http, Duration::from_secs(60));
    assert_eq!(code, 1);
    assert!(
        out.contains("Telegram error: getMe: network error: "),
        "{out}"
    );
    assert!(!out.contains("SECRET") && !out.contains("111:"), "{out}");
}

fn timed_out(claude: &str, secs: u64) -> Version {
    check::claude_version(&[claude.to_owned()], Duration::from_secs(secs)).unwrap()
}

/// Python: `subprocess.run(["sh", "-c", "sleep 5 & echo v"], capture_output=True, timeout=1)` raises
/// `TimeoutExpired` after 1 s, because the grandchild holds the pipe; the direct child has long exited.
#[test]
fn a_grandchild_holding_the_pipe_counts_against_the_timeout() {
    let root = dir();
    let claude = script(&root, "claude", "sleep 5 &\necho v");
    let started = std::time::Instant::now();
    match timed_out(&claude, 1) {
        Version::NotRunnable(m) => assert_eq!(
            m,
            format!("Command '['{claude}', '--version']' timed out after 1 seconds")
        ),
        other => panic!("{other:?}"),
    }
    let took = started.elapsed();
    assert!(
        took >= Duration::from_millis(900) && took < Duration::from_secs(3),
        "{took:?}"
    );
}

/// Both pipes closed but the child itself still running: `communicate` waits for the child inside the deadline.
#[test]
fn a_child_that_closed_its_pipes_and_runs_on_times_out() {
    let root = dir();
    let claude = script(&root, "claude", "exec >&- 2>&-\nsleep 30");
    let started = std::time::Instant::now();
    assert!(
        matches!(timed_out(&claude, 1), Version::NotRunnable(m) if m.contains("timed out after 1 seconds"))
    );
    assert!(started.elapsed() < Duration::from_secs(5));
}

#[test]
fn undecodable_output_is_a_unicode_decode_error_with_pythons_reason() {
    let root = dir();
    for (printf, want) in [
        (
            r"ok\344\270",
            "'utf-8' codec can't decode bytes in position 2-3: unexpected end of data",
        ),
        (
            r"\344A",
            "'utf-8' codec can't decode byte 0xe4 in position 0: invalid continuation byte",
        ),
        (
            r"\344\270A",
            "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte",
        ),
        (
            r"\355\240A",
            "'utf-8' codec can't decode byte 0xed in position 0: invalid continuation byte",
        ),
        (
            r"\377",
            "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte",
        ),
    ] {
        let claude = script(&root, "claude", &format!("printf '{printf}'"));
        let e = check::claude_version(&[claude], Duration::from_secs(60)).unwrap_err();
        assert_eq!(e.error_type, "UnicodeDecodeError");
        assert_eq!(e.message, want);
    }
}

#[test]
fn a_config_file_that_is_not_utf8_names_pythons_reason() {
    let root = dir();
    let path = root.join("bad.toml");
    std::fs::write(&path, b"x = \"\xe4\xb8\"\n").unwrap();
    let env = LoadEnv {
        vars: HashMap::new(),
        host: Host {
            home: None,
            cwd: root.clone(),
            passwd: "/etc/passwd".into(),
            uid: 0,
        },
    };
    match load_config(&path.to_string_lossy(), &env) {
        Err(ampi_bridge::config::ConfigError::Crash(c)) => {
            assert_eq!(c.error_type, "UnicodeDecodeError");
            assert_eq!(
                c.message,
                "'utf-8' codec can't decode bytes in position 5-6: invalid continuation byte"
            );
        }
        _ => panic!("expected a crash"),
    }
}

/// Python: `Path("<ws>/CLAUDE.md").is_file()` raises `PermissionError` when the workspace cannot be searched.
#[test]
fn an_unsearchable_workspace_crashes_like_python() {
    if rustix::process::getuid().as_raw() == 0 {
        return;
    }
    let root = dir();
    let claude = script(&root, "claude", "echo v");
    let cfg = config(&root, &claude, true);
    let ws = root.join("ws");
    std::fs::set_permissions(&ws, std::fs::Permissions::from_mode(0o000)).unwrap();
    let http = Arc::new(ScriptedHttp::new());
    http.ok(json!({"username": "b"}));
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()
        .unwrap();
    let mut out = Vec::new();
    let res = rt.block_on(check::run(
        &cfg,
        &mut out,
        http,
        Arc::new(ManualClock::new()),
        Duration::from_secs(60),
    ));
    std::fs::set_permissions(&ws, std::fs::Permissions::from_mode(0o755)).unwrap();
    let c = res.unwrap_err();
    assert_eq!(c.error_type, "PermissionError");
    assert_eq!(
        c.message,
        format!(
            "[Errno 13] Permission denied: '{}'",
            ws.join("CLAUDE.md").display()
        )
    );
}
