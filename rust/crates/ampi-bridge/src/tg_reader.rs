//! The one request of `tg_reader.client.request` that the bot makes: Telegram's own transcript of a voice message
//! (`bot.py:928-944`), asked of tg-reader, which reads the owner's own Telegram account (a tool, not the channel's:
//! design 19.1).
//!
//! `request` has Python's blocking socket semantics: the timeout applies to each operation (connect, send, every
//! receive), a socket that does not exist or refuses is a reply that says so (not an exception), and a failure while
//! talking is "the Telegram reader didn't answer (ExcName)". Anything else (a timeout while connecting, a connect
//! error of another kind) is an exception in Python and an `Err` here.

use std::io;
use std::path::Path;
use std::time::Duration;

use pyjson::{Dict, DumpOptions, PyStr, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;

use crate::services::{exception_name, parse_reply};

fn error_reply(text: &str) -> Dict {
    let mut d = Dict::new();
    d.insert(PyStr::from("ok"), Value::Bool(false));
    d.insert(PyStr::from("error"), Value::str(text));
    d
}

/// `tg_reader.client.request(payload, path, timeout)`: the reply (a dict; anything else Python's `json.loads` gives is
/// `Err`, as the `AttributeError` its caller would raise).
///
/// # Errors
/// What Python raises: a connect that times out or fails in another way than "no such socket", "refused" or "no
/// permission"; a payload that is not JSON; a reply that is not a dict.
pub async fn request(payload: &Value, path: &Path, timeout: Duration) -> Result<Dict, String> {
    let shown = path.to_string_lossy();
    let mut stream = match tokio::time::timeout(timeout, UnixStream::connect(path)).await {
        Ok(Ok(s)) => s,
        Ok(Err(e)) => {
            return match exception_name(&e) {
                "FileNotFoundError" | "ConnectionRefusedError" => Ok(error_reply(
                    "the Telegram reader isn't running (service tg-reader on the server); if its Telegram login was lost, the owner has to log it in again (tg-reader login-qr, docs/SETUP.md)",
                )),
                "PermissionError" => Ok(error_reply(&format!(
                    "no permission to use {shown} (is this user in the tgread group?)"
                ))),
                other => Err(format!("{other}: {e}")),
            };
        }
        Err(_) => return Err("TimeoutError: timed out".to_owned()),
    };
    let mut line = pyjson::dumps(payload, &DumpOptions::default()).map_err(|e| format!("{e:?}"))?;
    line.push('\n');
    let talk = async {
        stream.write_all(line.as_bytes()).await?;
        let mut data = Vec::new();
        let mut chunk = vec![0u8; 65536];
        loop {
            let n = tokio::time::timeout(timeout, stream.read(&mut chunk))
                .await
                .map_err(|_| io::Error::from_raw_os_error(110))??;
            if n == 0 {
                return Ok::<_, io::Error>(data);
            }
            data.extend_from_slice(&chunk[..n]);
        }
    };
    let data = match tokio::time::timeout(timeout, talk).await {
        Ok(Ok(d)) => d,
        Ok(Err(e)) => {
            return Ok(error_reply(&format!(
                "the Telegram reader didn't answer ({})",
                exception_name(&e)
            )));
        }
        Err(_) => {
            return Ok(error_reply(
                "the Telegram reader didn't answer (TimeoutError)",
            ));
        }
    };
    match parse_reply(&data) {
        None => Ok(error_reply("the Telegram reader sent a broken reply")),
        Some(mut v) => match &mut v {
            Value::Dict(d) => Ok(std::mem::take(d)),
            _ => Err("AttributeError: the reply is not a dict".to_owned()),
        },
    }
}
