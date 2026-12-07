//! `ask_bridge`: one connection to the bridge's permission socket, one request line, one reply line.
//!
//! The socket is never half-closed and nothing is written after the request: the bridge counts an EOF while a
//! request is open as "the run is gone" and withdraws the owner's question (design S4). The connection simply
//! stays open until the reply, the bridge closing it, or [`WAIT`] seconds without a byte.

use std::ffi::OsStr;
use std::io::{ErrorKind, Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

use pyjson::{Dict, DumpOptions, LoadErrorKind, PyStr, Value};

use crate::oserr::{io_error_text, os_error_text};
use crate::pytypes::{decode_escape, dict_of, to_mapped, unmap};
use crate::utf8::decode_json_bytes;

/// How long a socket operation may wait (`WAIT` in the Python): the bridge times requests out itself, earlier.
pub const WAIT: Duration = Duration::from_secs(1800);

/// `sizeof(sockaddr_un.sun_path)`.
const SUN_PATH: usize = 108;

/// Why a round trip failed: a text for `the bridge didn't answer (...)` (Python's `OSError` / `ValueError`), or an
/// exception Python's `except (OSError, ValueError, AttributeError)` does not catch.
enum Fail {
    Answer(String),
    Internal(String),
}

/// Asks the bridge. The reply is a dict: the bridge's, `{}` when it is not an object or empty, and
/// `{"error": "the bridge didn't answer (...)"}` when the round trip failed. `Err` is an exception Python lets
/// through to `_call` (`internal error: ...`).
///
/// # Errors
/// The text of an exception that `ask_bridge` does not catch (a nesting too deep to encode or decode).
pub fn ask_bridge(mut payload: Dict) -> Result<Dict, String> {
    let run = std::env::var_os("AMPI_RUN")
        .map(|v| decode_escape(v.as_bytes()))
        .unwrap_or_default();
    payload.insert(PyStr::from("run"), Value::Str(run));
    let path = std::env::var_os("AMPI_PERMISSION_SOCKET").unwrap_or_default();
    match round_trip(path.as_bytes(), &Value::Dict(payload)) {
        Ok(reply) => Ok(reply),
        Err(Fail::Answer(why)) => {
            let message = PyStr::from(format!("the bridge didn't answer ({why})"));
            let mut d = Dict::new();
            d.insert(PyStr::from("error"), Value::Str(message));
            Ok(d)
        }
        Err(Fail::Internal(why)) => Err(why),
    }
}

fn connect(path: &[u8]) -> Result<UnixStream, Fail> {
    if path.is_empty() {
        // (Python builds an address of length 0: the kernel says EINVAL)
        return Err(Fail::Answer(os_error_text(22)));
    }
    if path.len() >= SUN_PATH {
        return Err(Fail::Answer("AF_UNIX path too long".to_owned()));
    }
    UnixStream::connect(Path::new(OsStr::from_bytes(path)))
        .map_err(|e| Fail::Answer(io_error_text(&e, false)))
}

fn round_trip(path: &[u8], payload: &Value) -> Result<Dict, Fail> {
    let mut stream = connect(path)?;
    let io_err = |e: std::io::Error| Fail::Answer(io_error_text(&e, true));
    stream.set_read_timeout(Some(WAIT)).map_err(io_err)?;
    stream.set_write_timeout(Some(WAIT)).map_err(io_err)?;
    let mut line = pyjson::dumps(payload, &DumpOptions::default())
        .map_err(|e| Fail::Internal(e.to_string()))?;
    line.push('\n');
    stream.write_all(line.as_bytes()).map_err(io_err)?;
    let data = read_reply(&mut stream).map_err(io_err)?;
    parse_reply(&data)
}

/// `while not data.endswith(b"\n"): chunk = s.recv(65536); if not chunk: break; data += chunk`.
fn read_reply(stream: &mut impl Read) -> std::io::Result<Vec<u8>> {
    let mut data = Vec::new();
    let mut buf = vec![0u8; 65536];
    while !data.ends_with(b"\n") {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => data.extend_from_slice(&buf[..n]),
            Err(e) if e.kind() == ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(data)
}

/// `reply = json.loads(data or b"{}"); return reply if isinstance(reply, dict) else {}`.
fn parse_reply(data: &[u8]) -> Result<Dict, Fail> {
    let data: &[u8] = if data.is_empty() { b"{}" } else { data };
    let text = decode_json_bytes(data).map_err(Fail::Answer)?;
    let (mapped, had_surrogate) = to_mapped(&text);
    let mut reply = pyjson::loads(&mapped).map_err(|e| match e.kind {
        LoadErrorKind::Recursion => Fail::Internal(e.to_string()),
        _ => Fail::Answer(e.to_string()),
    })?;
    if had_surrogate {
        unmap(&mut reply);
    }
    Ok(take_dict(&mut reply))
}

/// The request of `approve`.
#[must_use]
pub fn permission_request(tool: PyStr, input: Value) -> Dict {
    into_dict(dict_of(vec![
        ("cmd", Value::str("permission")),
        ("tool", Value::Str(tool)),
        ("input", input),
    ]))
}

/// The request of `install_system_packages`.
#[must_use]
pub fn packages_request(packages: Value, reason: PyStr) -> Dict {
    into_dict(dict_of(vec![
        ("cmd", Value::str("packages")),
        ("packages", packages),
        ("reason", Value::Str(reason)),
    ]))
}

fn into_dict(mut v: Value) -> Dict {
    take_dict(&mut v)
}

/// The dict inside a value (empty for anything else).
fn take_dict(v: &mut Value) -> Dict {
    match v {
        Value::Dict(d) => std::mem::take(d),
        _ => Dict::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(d: Dict) -> String {
        let mut d = d;
        d.insert(PyStr::from("run"), Value::str("tok\u{e9}"));
        pyjson::dumps(&Value::Dict(d), &DumpOptions::default()).unwrap()
    }

    #[test]
    fn request_lines_are_pythons() {
        let input =
            pyjson::loads("{\"command\": \"echo \u{e9} \u{1F600}\", \"n\": null, \"f\": 1.5}")
                .unwrap();
        assert_eq!(
            line(permission_request(PyStr::from("B\u{e4}sh"), input)),
            "{\"cmd\": \"permission\", \"tool\": \"B\\u00e4sh\", \"input\": {\"command\": \"echo \\u00e9 \\ud83d\\ude00\", \"n\": null, \"f\": 1.5}, \"run\": \"tok\\u00e9\"}"
        );
        let pk = pyjson::loads("[\"a\", \"b\"]").unwrap();
        assert_eq!(
            line(packages_request(pk, PyStr::from("None"))),
            "{\"cmd\": \"packages\", \"packages\": [\"a\", \"b\"], \"reason\": \"None\", \"run\": \"tok\\u00e9\"}"
        );
    }

    #[test]
    fn replies_that_are_not_objects_are_empty() {
        for data in [&b""[..], b"[1]\n", b"null\n", b"\"x\"\n", b"5\n", b"true\n"] {
            assert!(
                parse_reply(data).ok().is_some_and(|d| d.is_empty()),
                "{data:?}"
            );
        }
        assert_eq!(
            parse_reply(b"{\"allow\": true}").ok().map(|d| d.len()),
            Some(1)
        );
    }

    #[test]
    fn unparseable_replies_say_why() {
        let why = |data: &[u8]| match parse_reply(data) {
            Err(Fail::Answer(t)) => t,
            _ => String::new(),
        };
        assert_eq!(
            why(b"garbage\n"),
            "Expecting value: line 1 column 1 (char 0)"
        );
        assert_eq!(
            why(b"{\n"),
            "Expecting property name enclosed in double quotes: line 2 column 1 (char 2)"
        );
        assert_eq!(
            why(b"{\"a\": 1}\n{\"a\": 1}\n"),
            "Extra data: line 2 column 1 (char 9)"
        );
        assert_eq!(
            why(b"\xff\n"),
            "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"
        );
    }

    #[test]
    fn surrogates_in_a_reply_survive() {
        let d = parse_reply(b"{\"message\": \"\xed\xa0\x80 \\udc80\"}")
            .ok()
            .unwrap_or_default();
        let text = pyjson::dumps(&Value::Dict(d), &DumpOptions::default()).unwrap();
        assert_eq!(text, "{\"message\": \"\\ud800 \\udc80\"}");
    }

    #[test]
    fn the_reply_is_read_until_a_newline_or_eof() {
        let mut parts = std::io::Cursor::new(b"{\"a\": 1}".to_vec());
        assert_eq!(read_reply(&mut parts).ok(), Some(b"{\"a\": 1}".to_vec()));
        let big = vec![b'x'; 200_000];
        let mut cur = std::io::Cursor::new([big.clone(), b"\n".to_vec()].concat());
        assert_eq!(read_reply(&mut cur).ok().map(|d| d.len()), Some(200_001));
    }

    #[test]
    fn connect_errors_are_pythons() {
        let why = |p: &[u8]| match connect(p) {
            Err(Fail::Answer(t)) => t,
            _ => String::new(),
        };
        assert_eq!(why(b""), "[Errno 22] Invalid argument");
        assert_eq!(why(&[b'/'; 108]), "AF_UNIX path too long");
        assert_eq!(
            why(b"/nonexistent-dir-for-test/x.sock"),
            "[Errno 2] No such file or directory"
        );
    }
}
