//! The binary on real pipes: stdin line splitting and exit codes.
#![allow(clippy::unwrap_used)]

use std::io::{Read, Write};
use std::process::{Command, Stdio};

const BIN: &str = env!("CARGO_BIN_EXE_permission-mcp");

/// One test at a time: a child another test forks while this one's pipe is open would keep the read end of a
/// "closed" stdout alive, and the write would not fail.
static ONE_AT_A_TIME: std::sync::Mutex<()> = std::sync::Mutex::new(());

fn serial() -> std::sync::MutexGuard<'static, ()> {
    ONE_AT_A_TIME
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
}

fn run(input: &[u8]) -> (String, Option<i32>) {
    let mut child = Command::new(BIN)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(input).unwrap();
    let mut out = String::new();
    child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut out)
        .unwrap();
    (out, child.wait().unwrap().code())
}

#[test]
fn a_cr_inside_a_message_is_whitespace_not_a_line_end() {
    let _one = serial();
    let (out, code) = run(b"{\"id\":1,\r\"method\":\"ping\"}\n");
    assert_eq!(out, "{\"jsonrpc\": \"2.0\", \"id\": 1, \"result\": {}}\n");
    assert_eq!(code, Some(0));
}

#[test]
fn two_messages_joined_by_cr_are_extra_data() {
    let _one = serial();
    let (out, _) = run(b"{\"id\":1,\"method\":\"ping\"}\r{\"id\":2,\"method\":\"ping\"}\r\n");
    assert_eq!(out, "");
}

#[test]
fn a_trailing_cr_is_stripped() {
    let _one = serial();
    let (out, _) = run(b"{\"id\":1,\"method\":\"ping\"}\r\n{\"id\":2,\"method\":\"ping\"}\r");
    assert_eq!(out.lines().count(), 2);
}

#[test]
fn a_broken_stdout_exits_120() {
    let _one = serial();
    let mut child = Command::new(BIN)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    drop(child.stdout.take()); // the reader is gone
    let mut stdin = child.stdin.take().unwrap();
    stdin
        .write_all(b"{\"id\":1,\"method\":\"ping\"}\n")
        .unwrap();
    drop(stdin);
    assert_eq!(child.wait().unwrap().code(), Some(120));
}

#[test]
fn a_worker_whose_write_failed_makes_the_exit_120_at_eof() {
    let _one = serial();
    let sock_dir = std::env::temp_dir().join(format!("pmcp-it-{}", std::process::id()));
    std::fs::create_dir_all(&sock_dir).unwrap();
    let mut child = Command::new(BIN)
        .env("AMPI_PERMISSION_SOCKET", sock_dir.join("none.sock"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    drop(child.stdout.take());
    let mut stdin = child.stdin.take().unwrap();
    stdin
        .write_all(b"{\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"nope\"}}\n")
        .unwrap();
    std::thread::sleep(std::time::Duration::from_millis(500)); // (the worker's write fails)
    drop(stdin);
    assert_eq!(child.wait().unwrap().code(), Some(120));
    let _ = std::fs::remove_dir_all(&sock_dir);
}
