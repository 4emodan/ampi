//! Plain-text logs of every conversation (`chatlog.py`): `<workspace>/chats/<conversation>/<YYYY-MM-DD>.md`, one
//! Markdown entry per message or reply. Every session can read what was said elsewhere.

use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};

use channel::ConvKey;
use jiff::{Timestamp, tz::TimeZone};
use pytext::strs;

/// `CHATS_DIR`.
pub const CHATS_DIR: &str = "chats";

/// `conversation_dir`: a group's folder (its topics below it), the private chat's `main`, or a private topic's
/// folder named after its title (`topic-<id>-<slug>`, the slug at most 40 characters).
#[must_use]
pub fn conversation_dir(
    workspace: &Path,
    key: &ConvKey,
    group_name: Option<&str>,
    title: Option<&str>,
) -> PathBuf {
    let thread = key.native().1;
    let root = workspace.join(CHATS_DIR);
    if let Some(name) = group_name.filter(|n| !n.is_empty()) {
        let base = root.join(name);
        return if thread == 0 {
            base
        } else {
            base.join(format!("topic-{thread}"))
        };
    }
    if thread == 0 {
        return root.join("private").join("main");
    }
    let slug = slug(title.unwrap_or(""));
    root.join("private").join(if slug.is_empty() {
        format!("topic-{thread}")
    } else {
        format!("topic-{thread}-{slug}")
    })
}

/// `re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40]`.
fn slug(title: &str) -> String {
    let mut out = String::new();
    let mut gap = false;
    for c in strs::lower(title).chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() {
            if gap {
                out.push('-');
                gap = false;
            }
            out.push(c);
        } else {
            gap = true;
        }
    }
    // (a leading or trailing run of other characters became a "-" in Python and was stripped again)
    out.trim_matches('-').chars().take(40).collect()
}

/// `append`: adds one entry to today's log file. Never fails: logging must not break a reply.
pub fn append(folder: &Path, who: &str, body: &str, when: Option<Timestamp>) {
    let when = when.unwrap_or_else(Timestamp::now).to_zoned(TimeZone::UTC);
    let path = folder.join(format!(
        "{:04}-{:02}-{:02}.md",
        when.year(),
        when.month(),
        when.day()
    ));
    let entry = format!(
        "### {:02}:{:02} UTC · {who}\n{}\n\n",
        when.hour(),
        when.minute(),
        strs::strip(body)
    );
    let write = || -> std::io::Result<()> {
        std::fs::create_dir_all(folder)?;
        let mut f = OpenOptions::new().create(true).append(true).open(&path)?;
        f.write_all(entry.as_bytes())
    };
    if let Err(e) = write() {
        log::warn!(target: "assistant_bridge.chatlog", "could not write chat log {}: {e}", path.display());
    }
}

/// `message_time`: when a message was written.
#[must_use]
pub fn message_time(sent_at: Option<i64>) -> Option<Timestamp> {
    sent_at.and_then(|s| Timestamp::from_second(s).ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn folders() {
        let ws = Path::new("/w");
        let k = |c, t| ConvKey::from_native(c, t);
        assert_eq!(
            conversation_dir(ws, &k(1, 0), None, None),
            Path::new("/w/chats/private/main")
        );
        assert_eq!(
            conversation_dir(ws, &k(1, 5), None, None),
            Path::new("/w/chats/private/topic-5")
        );
        assert_eq!(
            conversation_dir(ws, &k(1, 5), None, Some("  Hello, World!! ")),
            Path::new("/w/chats/private/topic-5-hello-world")
        );
        assert_eq!(
            conversation_dir(ws, &k(-1, 0), Some("clip"), None),
            Path::new("/w/chats/clip")
        );
        assert_eq!(
            conversation_dir(ws, &k(-1, 9), Some("clip"), None),
            Path::new("/w/chats/clip/topic-9")
        );
        assert_eq!(slug(&"a".repeat(60)).len(), 40);
        assert_eq!(slug("---"), "");
    }

    #[test]
    fn entries_are_appended() {
        let dir = std::env::temp_dir().join(format!("ampi-chatlog-{}", std::process::id()));
        let folder = dir.join("a").join("b");
        let when = Timestamp::from_second(1_700_000_000).ok();
        append(&folder, "Owner", "  hello \n", when);
        append(&folder, "Assistant", "hi", when);
        let text = std::fs::read_to_string(folder.join("2023-11-14.md")).unwrap_or_default();
        assert_eq!(
            text,
            "### 22:13 UTC · Owner\nhello\n\n### 22:13 UTC · Assistant\nhi\n\n"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
