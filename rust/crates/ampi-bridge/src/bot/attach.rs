//! Incoming files (`bot.py:848-944`): the batch's prompts, the download of each attachment into `inbox/`, and the
//! transcript of a voice or video message.

use std::sync::OnceLock;

use channel::Attachment;
use pyjson::Value;
use pytext::pyre::{Flags, PyRegex};
use pytext::strs;

use super::{Bot, BotError, ConvKey, LOG, Message, MessageId, Res};

/// `MAX_DOWNLOAD_BYTES`: the Bot API's download limit on Telegram's servers.
const MAX_DOWNLOAD_BYTES: u64 = 20 * 1024 * 1024;
/// `TRANSCRIPT_WAIT`: seconds to wait for Telegram's transcript of a voice message.
const TRANSCRIPT_WAIT: f64 = 60.0;
/// `TRANSCRIPT_POLL`.
const TRANSCRIPT_POLL: f64 = 3.0;

/// `_safe_name`: `re.sub(r"[^\w.\-]+", "_", Path(name).name).strip("._")` cut to 100 characters, or `file`.
pub(super) fn safe_name(name: &str) -> String {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    let re = RE
        .get_or_init(|| PyRegex::new(r"[^\w.\-]+", Flags::NONE).ok())
        .as_ref();
    // `Path(name).name`: the last component; `.` and empty components do not count
    let last = name
        .split('/')
        .rfind(|c| !c.is_empty() && *c != ".")
        .unwrap_or("");
    let replaced = re
        .and_then(|re| re.sub(last, "_", 0).ok())
        .unwrap_or_else(|| last.to_owned());
    let stripped = replaced.trim_matches(['.', '_']);
    if stripped.is_empty() {
        "file".to_owned()
    } else {
        stripped.chars().take(100).collect()
    }
}

/// `datetime.now().strftime("%Y-%m-%d/%H%M%S")` in the server's local time.
pub(super) fn stamp_at(at: jiff::Timestamp, zone: &jiff::tz::TimeZone) -> String {
    let now = at.to_zoned(zone.clone());
    format!(
        "{:04}-{:02}-{:02}/{:02}{:02}{:02}",
        now.year(),
        now.month(),
        now.day(),
        now.hour(),
        now.minute(),
        now.second()
    )
}

impl Bot {
    /// The loop of `_process` that builds the prompts: the conversation is read before and after, and when it changed
    /// meanwhile (a `/reset`, `/social`) the bodies are built again, three times at most (quotes may no longer belong
    /// in it). `Ok(None)`: it changed every time. Each body with the index of its message; empty ones are left out.
    pub(super) async fn build_bodies(
        &self,
        key: &ConvKey,
        msgs: &[Message],
        protected: &[MessageId],
        private: bool,
    ) -> Res<Option<Vec<(usize, String)>>> {
        let name = &self.profile.name;
        for _ in 0..3 {
            let before = self.store.get_conversation(name, key)?;
            let in_social = private && before.as_ref().is_some_and(|c| c.social);
            let mut bodies = Vec::new();
            for (i, m) in msgs.iter().enumerate() {
                let body = self
                    .build_prompt(m, in_social, protected.contains(&m.at.id))
                    .await?;
                if !body.is_empty() {
                    bodies.push((i, body));
                }
            }
            let after = self.store.get_conversation(name, key)?;
            let shape = |c: &Option<crate::store::Conversation>| {
                c.as_ref().map(|c| (c.session_id.clone(), c.social))
            };
            if shape(&after) == shape(&before) {
                return Ok(Some(bodies));
            }
        }
        Ok(None)
    }

    /// `_save_attachments`: each file into `inbox/<date>/<time>_<name>` of the workspace; the lines that tell claude
    /// where they are (or why they are not).
    pub(super) async fn save_attachments(&self, files: &[Attachment]) -> Res<Vec<String>> {
        let stamp = stamp_at(jiff::Timestamp::now(), &crate::zone::local());
        let mut notes = Vec::new();
        for a in files {
            let kind = a.kind.label();
            let name = &a.name;
            let rel = format!("inbox/{stamp}_{}", safe_name(name));
            let size = a.size.unwrap_or(0);
            if size > MAX_DOWNLOAD_BYTES {
                notes.push(format!(
                    "- {name} ({kind}, {} MB): too large to download through the Bot API",
                    size / 1_000_000
                ));
                continue;
            }
            if let Err(e) = self
                .channel
                .fetch(a, &self.profile.workspace.join(&rel))
                .await
            {
                log::warn!(target: LOG, "[{}] could not download {name}: {e}", self.profile.name);
                notes.push(format!("- {name} ({kind}): download failed"));
                continue;
            }
            let mut line = format!("- {rel} ({kind})");
            if a.kind.has_transcript()
                && let Some(socket) = self.extras().tg_socket.as_deref()
                && let Some(ctx) = &a.transcript
            {
                line.push_str("\n  ");
                line.push_str(&self.transcript(ctx, socket).await?);
            }
            notes.push(line);
        }
        Ok(notes)
    }

    /// `_transcript`: Telegram's own transcript of the owner's voice message, asked for through tg-reader (as the
    /// owner's account). In a private chat the account sees it in its chat with this bot.
    pub(super) async fn transcript(
        &self,
        ctx: &channel::TranscriptCtx,
        socket: &std::path::Path,
    ) -> Res<String> {
        use permission_mcp::pytypes::{dict_of, get, py_str, truthy};
        let int = |v: Option<i64>| v.map_or(Value::Null, Value::int);
        let ask = dict_of(vec![
            ("cmd", Value::str("voice")),
            ("chat", int(ctx.peer)),
            ("date", int(ctx.date)),
            ("duration", Value::int(i64::from(ctx.duration))),
        ]);
        let started = tokio::time::Instant::now();
        loop {
            let resp = crate::tg_reader::request(&ask, socket, std::time::Duration::from_secs(30))
                .await
                .map_err(BotError)?;
            if !get(&resp, "ok").is_some_and(truthy) {
                let why = match get(&resp, "error") {
                    Some(v) if truthy(v) => py_str(v).to_string_lossy().into_owned(),
                    _ => "failed".to_owned(),
                };
                let why: String = why.chars().take(300).collect();
                return Ok(format!("(no transcript: {why})"));
            }
            if !get(&resp, "pending").is_some_and(truthy) {
                let text = match get(&resp, "text") {
                    Some(v) if truthy(v) => py_str(v).to_string_lossy().into_owned(),
                    _ => String::new(),
                };
                let text = strs::strip(&text);
                return Ok(if text.is_empty() {
                    "(Telegram's transcript is empty)".to_owned()
                } else {
                    format!("Telegram's transcript: {text}")
                });
            }
            if started.elapsed().as_secs_f64() + TRANSCRIPT_POLL > TRANSCRIPT_WAIT {
                return Ok(format!(
                    "(no transcript: Telegram hadn't finished it after {TRANSCRIPT_WAIT:.0} s)"
                ));
            }
            tokio::time::sleep(std::time::Duration::from_secs_f64(TRANSCRIPT_POLL)).await;
        }
    }
}
