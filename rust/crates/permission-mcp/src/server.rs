//! The JSON-RPC side: `Server.handle`, `_call` and `call_tool` of the Python, and the stdin loop of `main`.

use std::io::{Read, Write};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};

use pyjson::{Dict, DumpOptions, PyStr, Value};

use crate::bridge::{ask_bridge, packages_request, permission_request};
use crate::pytypes::{dict_of, get, is_str, py_str, to_mapped, truthy, unmap};
use crate::stdin::LineSplitter;

/// The protocol version answered when the client names none.
pub const PROTOCOL: &str = "2025-06-18";

/// `json.dumps(TOOLS)`: the two tool definitions, byte for byte.
pub const TOOLS_JSON: &str = concat!(
    r#"[{"name": "approve", "description": "Permission prompt for Claude Code (used automatically; don't call it yourself).", "#,
    r#""inputSchema": {"type": "object", "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"}, "#,
    r#""tool_use_id": {"type": "string"}}, "required": ["tool_name", "input"]}}, "#,
    r#"{"name": "install_system_packages", "description": "Ask the owner to install Ubuntu packages on the server with apt "#,
    r#"(e.g. librsvg2-bin, ffmpeg). The owner sees the packages, what apt would add with them, and your reason, and "#,
    r#"approves or rejects in Telegram; this call waits for the answer. Use it only for programs or system libraries; "#,
    r#"install Python packages into a virtualenv in your workspace instead.", "inputSchema": {"type": "object", "#,
    r#""properties": {"packages": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10, "#,
    r#""description": "Ubuntu package names"}, "reason": {"type": "string", "description": "One sentence for the owner: "#,
    r#"what you need them for"}}, "required": ["packages", "reason"]}}]"#,
);

/// Numbers the worker threads like Python (`Thread-N (_call)`), for the one thing they print.
static THREADS: AtomicU32 = AtomicU32::new(0);

/// A process-ending failure of the Python main thread: the text of its last traceback line.
type Crash = String;

fn dumps(v: &Value) -> Result<String, String> {
    pyjson::dumps(v, &DumpOptions::default()).map_err(|e| e.to_string())
}

/// `Server.send`: one line on stdout, written whole and flushed.
/// A failed write is remembered: Python's buffer keeps the unwritten line, so its flush at exit fails too and the
/// exit status becomes 120 (whatever it would have been).
fn send(line: &str) -> std::io::Result<()> {
    let mut out = std::io::stdout().lock();
    let r = out
        .write_all(line.as_bytes())
        .and_then(|()| out.write_all(b"\n"))
        .and_then(|()| out.flush());
    if r.is_err() {
        STDOUT_FAILED.store(true, Ordering::SeqCst);
    }
    r
}

/// Whether any write to stdout has failed.
static STDOUT_FAILED: AtomicBool = AtomicBool::new(false);

/// The exit status: `base`, or 120 once a write to stdout has failed (`Py_FinalizeEx` cannot flush).
fn exit_status(base: i32) -> i32 {
    if STDOUT_FAILED.load(Ordering::SeqCst) {
        120
    } else {
        base
    }
}

fn send_value(v: &Value) -> Result<(), String> {
    let line = dumps(v)?;
    send(&line).map_err(|e| {
        format!(
            "BrokenPipeError: {}",
            crate::oserr::io_error_text(&e, false)
        )
    })
}

fn rpc(id: &Value, member: &str, body: Value) -> Value {
    dict_of(vec![
        ("jsonrpc", Value::str("2.0")),
        ("id", id.clone()),
        (member, body),
    ])
}

fn attr_error(v: &Value, attr: &str) -> String {
    format!(
        "AttributeError: '{}' object has no attribute '{attr}'",
        v.type_name()
    )
}

/// `Server.handle`. `Err` is an exception the Python main thread does not catch (it dies with a traceback).
///
/// # Errors
/// The last line of that traceback.
pub fn handle(msg: &Dict) -> Result<(), Crash> {
    let mid = get(msg, "id").cloned().unwrap_or(Value::Null);
    let method = get(msg, "method");
    let empty = Value::Dict(Dict::new());
    let params = match get(msg, "params") {
        Some(p) if truthy(p) => p,
        _ => &empty,
    };
    if is_str(method, "initialize") {
        let Value::Dict(p) = params else {
            return Err(attr_error(params, "get"));
        };
        let version = match get(p, "protocolVersion") {
            Some(v) if truthy(v) => v.clone(),
            _ => Value::str(PROTOCOL),
        };
        let result = dict_of(vec![
            ("protocolVersion", version),
            ("capabilities", dict_of(vec![("tools", dict_of(vec![]))])),
            (
                "serverInfo",
                dict_of(vec![
                    ("name", Value::str("ampi")),
                    ("version", Value::str("1")),
                ]),
            ),
        ]);
        send_value(&rpc(&mid, "result", result))
    } else if is_str(method, "tools/list") {
        let id = dumps(&mid)?;
        send(&format!(
            "{{\"jsonrpc\": \"2.0\", \"id\": {id}, \"result\": {{\"tools\": {TOOLS_JSON}}}}}"
        ))
        .map_err(|e| {
            format!(
                "BrokenPipeError: {}",
                crate::oserr::io_error_text(&e, false)
            )
        })
    } else if is_str(method, "tools/call") {
        // Waiting for the owner can take minutes: answer in a thread so pings etc. still get replies.
        let (id, params) = (mid, params.clone());
        let n = THREADS.fetch_add(1, Ordering::Relaxed) + 1;
        let spawned = std::thread::Builder::new()
            .stack_size(64 << 20)
            .spawn(move || call_thread(&id, &params, n));
        spawned
            .map(drop)
            .map_err(|e| format!("RuntimeError: can't start new thread ({e})"))
    } else if mid != Value::Null {
        let known = match method {
            Some(Value::Str(s)) => {
                let b = s.as_wtf8();
                b == b"ping" || b.ends_with(b"/list") || b == b"server/discover"
            }
            Some(other) if truthy(other) => return Err(attr_error(other, "endswith")),
            _ => false,
        };
        if known {
            send_value(&rpc(&mid, "result", dict_of(vec![])))
        } else {
            let error = dict_of(vec![
                ("code", Value::int(-32601)),
                ("message", Value::str("method not found")),
            ]);
            send_value(&rpc(&mid, "error", error))
        }
    } else {
        Ok(())
    }
}

/// `Server._call`, run on its own thread. Python's thread dies with a traceback when `params` is not an object
/// (the `.get` is outside its `try`); nothing is answered and the server goes on.
fn call_thread(mid: &Value, params: &Value, n: u32) {
    let Value::Dict(p) = params else {
        eprintln!(
            "Exception in thread Thread-{n} (_call):\nTraceback (most recent call last):\n{}",
            attr_error(params, "get")
        );
        return;
    };
    let no_args = Dict::new();
    let args = match get(p, "arguments") {
        Some(Value::Dict(d)) => d,
        _ => &no_args,
    };
    let name = get(p, "name").map_or_else(PyStr::new, py_str);
    let (text, is_error) = match call_tool(&name, args) {
        Ok(r) => r,
        // never leave Claude Code waiting
        Err(e) => (
            Value::Str(PyStr::from(format!("internal error: {e}"))),
            true,
        ),
    };
    let content = dict_of(vec![("type", Value::str("text")), ("text", text)]);
    let result = dict_of(vec![
        ("content", Value::List(vec![content])),
        ("isError", Value::Bool(is_error)),
    ]);
    if let Err(e) = send_value(&rpc(mid, "result", result)) {
        eprintln!(
            "Exception in thread Thread-{n} (_call):\nTraceback (most recent call last):\n{e}"
        );
    }
}

/// `call_tool`: the text (any JSON value, as the bridge sent it) and whether it is an error.
fn call_tool(name: &PyStr, args: &Dict) -> Result<(Value, bool), String> {
    match name.as_wtf8() {
        b"approve" => {
            let tool_input = match get(args, "input") {
                Some(Value::Dict(d)) => Value::Dict(d.clone()),
                _ => Value::Dict(Dict::new()),
            };
            let tool = get(args, "tool_name").map_or_else(PyStr::new, py_str);
            let reply = ask_bridge(permission_request(tool, tool_input.clone()))?;
            let decision = if get(&reply, "allow").is_some_and(truthy) {
                dict_of(vec![
                    ("behavior", Value::str("allow")),
                    ("updatedInput", tool_input),
                ])
            } else {
                let message = ["message", "error"]
                    .iter()
                    .filter_map(|k| get(&reply, k))
                    .find(|v| truthy(v))
                    .cloned()
                    .unwrap_or_else(|| Value::str("Not approved."));
                dict_of(vec![("behavior", Value::str("deny")), ("message", message)])
            };
            Ok((Value::Str(PyStr::from(dumps(&decision)?)), false))
        }
        b"install_system_packages" => {
            let packages = get(args, "packages");
            let Some(Value::List(items)) = packages else {
                return Ok((Value::str("packages must be a list of package names"), true));
            };
            if !items.iter().all(|p| matches!(p, Value::Str(_))) {
                return Ok((Value::str("packages must be a list of package names"), true));
            }
            let reason = get(args, "reason").map_or_else(PyStr::new, py_str);
            let reply = ask_bridge(packages_request(Value::List(items.clone()), reason))?;
            if let Some(error) = get(&reply, "error").filter(|e| truthy(e)) {
                return Ok((error.clone(), true));
            }
            let text = get(&reply, "text")
                .cloned()
                .unwrap_or_else(|| Value::str(""));
            Ok((text, !get(&reply, "ok").is_some_and(truthy)))
        }
        _ => {
            let mut text = PyStr::from("unknown tool ");
            text.push_py(name);
            Ok((Value::Str(text), true))
        }
    }
}

/// One stdin line (`main`'s loop body): strip, skip blanks and anything that is not a JSON object.
fn process_line(line: &[u8]) -> Result<(), Crash> {
    let text = crate::pytypes::decode_escape(line);
    let (mapped, had_surrogate) = to_mapped(&text);
    let stripped = pytext::strs::strip(&mapped);
    if stripped.is_empty() {
        return Ok(());
    }
    match pyjson::loads(stripped) {
        Err(e) if e.kind == pyjson::LoadErrorKind::Recursion => {
            Err(format!("RecursionError: {}", e.msg))
        }
        Err(_) => Ok(()), // (ValueError: skipped)
        Ok(mut msg) => {
            if had_surrogate {
                unmap(&mut msg);
            }
            match &msg {
                Value::Dict(d) => handle(d),
                _ => Ok(()),
            }
        }
    }
}

fn crash(text: &str) -> ! {
    eprintln!("Traceback (most recent call last):\n{text}");
    std::process::exit(exit_status(1));
}

/// `main()`: serve stdin until EOF, then exit 0 at once (a call still waiting is abandoned: its socket closes with
/// the process, and nothing more is written).
pub fn run() {
    let mut stdin = std::io::stdin().lock();
    let mut splitter = LineSplitter::default();
    let mut chunk = vec![0u8; 65536];
    loop {
        let lines = match stdin.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => splitter.feed(&chunk[..n]),
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            // (Python raises the OSError out of `for line in sys.stdin`)
            Err(e) => crash(&format!(
                "OSError: {}",
                crate::oserr::io_error_text(&e, false)
            )),
        };
        for line in lines {
            if let Err(text) = process_line(&line) {
                crash(&text);
            }
        }
    }
    for line in splitter.finish() {
        if let Err(text) = process_line(&line) {
            crash(&text);
        }
    }
    std::process::exit(exit_status(0));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_tools_text_is_what_json_dumps_writes() {
        let v = pyjson::loads(TOOLS_JSON).unwrap();
        assert_eq!(dumps(&v).unwrap(), TOOLS_JSON);
        assert!(TOOLS_JSON.is_ascii());
    }

    fn call(name: &str, args: &str) -> (Value, bool) {
        let mut v = pyjson::loads(args).unwrap();
        let Value::Dict(a) = &mut v else {
            panic!("not an object")
        };
        call_tool(&PyStr::from(name), a).unwrap()
    }

    #[test]
    fn calls_that_never_reach_the_bridge() {
        assert_eq!(call("nope", "{}"), (Value::str("unknown tool nope"), true));
        for a in [
            "{}",
            "{\"reason\": \"r\"}",
            "{\"packages\": \"x\"}",
            "{\"packages\": [\"a\", 1]}",
            "{\"packages\": null}",
        ] {
            assert_eq!(
                call("install_system_packages", a),
                (Value::str("packages must be a list of package names"), true),
                "{a}"
            );
        }
    }

    #[test]
    fn responses_are_json_dumps_lines() {
        let id = pyjson::loads("{\"a\": [1, 2.5]}").unwrap();
        let line = dumps(&rpc(&id, "result", dict_of(vec![]))).unwrap();
        assert_eq!(
            line,
            "{\"jsonrpc\": \"2.0\", \"id\": {\"a\": [1, 2.5]}, \"result\": {}}"
        );
        let content = dict_of(vec![
            ("type", Value::str("text")),
            ("text", Value::str("\u{e9} \u{1F600}")),
        ]);
        let result = dict_of(vec![
            ("content", Value::List(vec![content])),
            ("isError", Value::Bool(false)),
        ]);
        assert_eq!(
            dumps(&rpc(&Value::Null, "result", result)).unwrap(),
            "{\"jsonrpc\": \"2.0\", \"id\": null, \"result\": {\"content\": [{\"type\": \"text\", \"text\": \"\\u00e9 \\ud83d\\ude00\"}], \"isError\": false}}"
        );
    }

    #[test]
    fn the_decision_text_is_escaped_twice() {
        let d = dict_of(vec![
            ("behavior", Value::str("deny")),
            ("message", Value::str("\u{e9}")),
        ]);
        let text = dumps(&d).unwrap();
        assert_eq!(text, "{\"behavior\": \"deny\", \"message\": \"\\u00e9\"}");
        let outer = dumps(&Value::Str(PyStr::from(text))).unwrap();
        assert_eq!(
            outer,
            "\"{\\\"behavior\\\": \\\"deny\\\", \\\"message\\\": \\\"\\\\u00e9\\\"}\""
        );
    }
}
