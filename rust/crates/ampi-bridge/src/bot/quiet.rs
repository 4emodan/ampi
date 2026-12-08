//! Device-quiet (`device_quiet.py` and `bot._typed_on_ampis_phone`): the owner's Telegram may be signed in on Ampi's own
//! phone, so Ampi could type there as the owner. Anything from the owner that arrives right after Ampi acted on that phone
//! is ignored, and they are told. `/cancel` always works, and so does rejecting an approval request.

use std::path::PathBuf;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use channel::{ConvKey, Inbound};
use permission_mcp::pytypes::{dict_of, get};
use pyjson::Value;
use pytext::pyre::{Flags, PyRegex};
use pytext::strs;

use super::Bot;
use crate::services::ask;

const LOG: &str = "assistant_bridge.device_quiet";
/// `DEVICE_QUIET`: seconds after an action on Ampi's phone in which the owner's input is ignored.
const DEVICE_QUIET: f64 = 20.0;
/// `device.quiet` is asked with this timeout.
const TIMEOUT: Duration = Duration::from_secs(3);

/// What `device.quiet` says: seconds since the last action on Ampi's phone, and the time of it.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Got {
    /// Seconds since the last action, if there was one.
    pub since: Option<f64>,
    /// Its time (Unix seconds).
    pub last: Option<f64>,
}

/// `DeviceQuiet`.
pub struct DeviceQuiet {
    socket: PathBuf,
    /// The tools said a phone is set up (remembered: when they cannot be asked, buttons wait).
    configured: AtomicBool,
}

/// `_num`: a number that is not a bool and not negative.
fn num(v: Option<&Value>) -> Option<f64> {
    let n = match v? {
        Value::Int(n) => n.to_f64()?,
        Value::Float(f) => *f,
        _ => return None,
    };
    (n >= 0.0).then_some(n)
}

impl DeviceQuiet {
    /// `DeviceQuiet(socket)`.
    #[must_use]
    pub fn new(socket: PathBuf) -> Self {
        Self {
            socket,
            configured: AtomicBool::new(false),
        }
    }

    /// `quiet.configured`.
    #[must_use]
    pub fn configured(&self) -> bool {
        self.configured.load(Ordering::SeqCst)
    }

    /// `check`: `None` when the tools cannot be asked.
    pub async fn check(&self) -> Option<Got> {
        let req = dict_of(vec![("cmd", Value::str("device.quiet"))]);
        let r = match ask(&self.socket, &req, TIMEOUT).await {
            Ok(r) => r,
            Err(e) => {
                log::info!(target: LOG, "device.quiet: {e}");
                return None;
            }
        };
        if !get(&r, "ok").is_some_and(permission_mcp::pytypes::truthy) {
            return None;
        }
        self.configured.store(
            matches!(get(&r, "configured"), Some(Value::Bool(true))),
            Ordering::SeqCst,
        );
        Some(Got {
            since: num(get(&r, "since")),
            last: num(get(&r, "last")),
        })
    }
}

fn matches_whole(cell: &'static OnceLock<Option<PyRegex>>, pattern: &str, text: &str) -> bool {
    cell.get_or_init(|| PyRegex::new(pattern, Flags::NONE).ok())
        .as_ref()
        .is_some_and(|re| re.fullmatch(text).ok().flatten().is_some())
}

fn is_cancel(text: &str) -> bool {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    matches_whole(&RE, r"/cancel(@\w+)?", text)
}

/// A button that only ever stops something: rejecting a request.
pub(super) fn is_reject(data: &str) -> bool {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    matches_whole(&RE, r"ap:\d+:\w+:(n|xreject)", data)
}

impl Bot {
    /// `_typed_on_ampis_phone`: whether the event is held (and the owner told).
    pub(super) async fn typed_on_ampis_phone(&self, ev: &Inbound) -> bool {
        let Some(quiet) = self.extras().quiet.as_ref() else {
            return false;
        };
        if !ev.from_owner() {
            return false;
        }
        if is_cancel(strs::strip(ev.cancel_text())) {
            return false;
        }
        let press = match ev {
            Inbound::Press(p) => Some(p),
            _ => None,
        };
        if press.is_some_and(|p| is_reject(&p.choice.0)) {
            return false; // rejecting a request only ever stops something
        }
        let is_message = press.is_none();
        let (hold, since) = match quiet.check().await {
            None => {
                // The tools can't say whether Ampi just acted on its phone: with a phone set up, everything waits
                // (/cancel and rejecting still work).
                (quiet.configured(), 0.0)
            }
            Some(Got { since, last }) => {
                // by when it was written, not when it arrived: a backlog or a restart doesn't let it through
                let near_last = is_message
                    && last.is_some_and(|last| {
                        ev.sent_at().is_some_and(|sent| {
                            #[allow(clippy::cast_precision_loss)]
                            let sent = sent as f64;
                            last - 5.0 <= sent && sent <= last + DEVICE_QUIET
                        })
                    });
                let mut hold = since.is_some_and(|s| s < DEVICE_QUIET) || near_last;
                if is_message && ev.deferred() && quiet.configured() {
                    hold = true; // scheduled or queued while offline: written at some other time
                }
                (hold, since.unwrap_or(0.0))
            }
        };
        if !hold {
            return false;
        }
        #[allow(clippy::cast_possible_truncation)]
        let wait = (DEVICE_QUIET - since).max(0.0) as i64 + 1;
        let note = format!(
            "⏸ Ignored: it was sent or arrived right after I acted on my own phone, where your Telegram is signed in, so it may not be from you. If it was you, send it again in {wait} s."
        );
        log::warn!(
            target: super::LOG,
            "[{}] owner {} ignored: Ampi acted on its phone {since:.0} s before",
            self.profile.name,
            if is_message { "message" } else { "button" }
        );
        match press {
            Some(p) => {
                let cut: String = note.chars().take(190).collect();
                let _ = self.channel.answer_press(&p.id, Some(&cut)).await;
            }
            None => {
                let to: Option<ConvKey> = ev.note_to();
                if let Some(to) = to {
                    let _ = self.send_plain(&to, &note, false).await;
                }
            }
        }
        true
    }
}
