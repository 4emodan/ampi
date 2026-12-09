//! Reactions on the owner's messages (`reactions.py`): Ampi's own (a `REACT: 👍` line in a reply, taken out of the
//! text) and the status of a task (seen / done / failed). The set Telegram allows is [`channel::ReactionSet`], given
//! by the channel.

use std::sync::OnceLock;

use channel::ReactionSet;
use pytext::pyre::{Flags, PyRegex};
use pytext::strs;

use crate::choice_id::{IntKey, python_int};

/// `SEEN`, `DONE`, `FAILED`.
pub const SEEN: &str = "👀";
/// A task is done.
pub const DONE: &str = "👌";
/// A task failed.
pub const FAILED: &str = "👎";
/// `MAX_PER_REPLY`.
pub const MAX_PER_REPLY: usize = 10;
/// `KEY`: the settings prefix of `/react`.
pub const KEY: &str = "react:";

/// `PROMPT`, with the emoji the channel allows (without the four it never offers).
#[must_use]
pub fn prompt(set: &ReactionSet) -> String {
    let shown: Vec<&str> = set
        .allowed()
        .iter()
        .map(String::as_str)
        .filter(|e| !["🖕", "💩", "🤮", "🤬"].contains(e))
        .collect();
    format!(
        "Each message of the owner starts with its id, e.g. [message 812] (not part of their words). You can put one emoji reaction on their messages in this conversation: a line `REACT: 👍` in your reply (their latest message) or `REACT 812: 🔥` (that one); a new one replaces the old, `REACT 812: none` removes it. Put these lines at the very end of the reply; they aren't shown. Use it for status or category, and when a reaction says enough instead of words (the reply may then be only that line). In private chats 👀 is shown while you work and 👌 after, unless you choose another. Telegram allows only: {}\n",
        shown.join(" ")
    )
}

/// `clean`: the emoji as Telegram wants it; `Some("")` removes; `None` if it isn't one of the list.
#[must_use]
pub fn clean(set: &ReactionSet, emoji: &str) -> Option<String> {
    let e = emoji.trim_matches(['`', '\'', '"']);
    if strs::lower(e) == "none" {
        return Some(String::new());
    }
    // (no skin tones there)
    let e: String = e
        .chars()
        .filter(|c| !('\u{1F3FB}'..='\u{1F3FF}').contains(c))
        .collect();
    let bare = e.replace('\u{FE0F}', "");
    for x in [e.as_str(), bare.as_str()] {
        let x = set.alias(x);
        if set.allows(x) {
            return Some(x.to_owned());
        }
    }
    None
}

struct Lines {
    react: PyRegex,
    control: PyRegex,
}

fn lines() -> Option<&'static Lines> {
    static RE: OnceLock<Option<Lines>> = OnceLock::new();
    RE.get_or_init(|| {
        Some(Lines {
            react: PyRegex::new(
                r"[ \t]*REACT(?:[ \t]+(\d{1,12}))?[ \t]*:[ \t]*(\S{1,12})[ \t]*",
                Flags::NONE,
            )
            .ok()?,
            control: PyRegex::new(r"[ \t]*(?:SEND_FILE:.+|NO_REPLY)[ \t]*", Flags::NONE).ok()?,
        })
    })
    .as_ref()
}

/// One reaction Ampi chose: a message id (`None` is the latest) and an emoji (`""` removes).
pub type Chosen = (Option<i64>, String);

/// `parse`: the text without its last REACT lines, and what they chose. Only at the very end, so a quoted email or a
/// code block in the middle means nothing.
#[must_use]
pub fn parse(set: &ReactionSet, text: &str) -> (String, Vec<Chosen>) {
    let Some(re) = lines() else {
        return (text.to_owned(), Vec::new());
    };
    let mut ls: Vec<&str> = strs::rstrip(text).split('\n').collect();
    let mut found: Vec<Chosen> = Vec::new();
    let mut other: Vec<String> = Vec::new();
    let mut kept: Vec<&str> = Vec::new();
    while let Some(last) = ls.last().copied() {
        let candidate = strs::strip(last).trim_matches('`');
        let m = re.react.fullmatch(candidate).ok().flatten();
        let control = m.is_none() && matches!(re.control.fullmatch(last), Ok(Some(_)));
        if m.is_none() && !control {
            break;
        }
        let Some(m) = m else {
            // the bridge's own lines may stand between
            kept.insert(0, last);
            ls.pop();
            continue;
        };
        ls.pop();
        let word = m.group(2).unwrap_or("");
        match clean(set, word) {
            Some(e) => {
                let id = m.group(1).and_then(python_int).and_then(|k| match k {
                    IntKey::Id(n) => i64::try_from(n).ok(),
                    IntKey::Other => None,
                });
                found.push((id, e));
            }
            None => other.push(word.to_owned()),
        }
        while ls.last().is_some_and(|l| strs::strip(l).is_empty()) {
            ls.pop();
        }
    }
    let mut rest = ls.join("\n");
    if !(!found.is_empty() || !other.is_empty()) || rest.matches("```").count() % 2 == 1 {
        // (inside an unclosed code block)
        return (text.to_owned(), Vec::new());
    }
    if strs::strip(&rest).is_empty() && found.is_empty() && kept.is_empty() {
        // an emoji Telegram doesn't offer as a reaction: then as text
        let reversed: Vec<&str> = other.iter().rev().map(String::as_str).collect();
        rest = reversed.join(" ");
    }
    let mut parts: Vec<&str> = vec![strs::strip(&rest)];
    parts.extend(kept.iter().copied());
    let out = strs::strip(&parts.join("\n")).to_owned();
    found.reverse();
    found.truncate(MAX_PER_REPLY);
    (out, found)
}

#[cfg(test)]
mod tests {
    use super::*;
    use channel_telegram::reactions::reaction_set;

    #[test]
    fn cleaning() {
        let set = reaction_set();
        assert_eq!(clean(&set, "👍").as_deref(), Some("👍"));
        assert_eq!(clean(&set, "`✅`").as_deref(), Some("👌"));
        assert_eq!(clean(&set, "None").as_deref(), Some(""));
        assert_eq!(clean(&set, "👍🏽").as_deref(), Some("👍"));
        assert_eq!(clean(&set, "🧿"), None);
    }

    #[test]
    fn parsing() {
        let set = reaction_set();
        let p = |t: &str| parse(&set, t);
        assert_eq!(p("hello"), ("hello".to_owned(), vec![]));
        assert_eq!(
            p("hello\nREACT: 👍"),
            ("hello".to_owned(), vec![(None, "👍".to_owned())])
        );
        assert_eq!(
            p("done\n\nREACT 812: 🔥\nREACT: none"),
            (
                "done".to_owned(),
                vec![(Some(812), "🔥".to_owned()), (None, String::new())]
            )
        );
        // only at the very end
        assert_eq!(p("REACT: 👍\nand more").1, vec![]);
        // an emoji that is no reaction, alone: shown as text
        assert_eq!(p("REACT: 🧿"), ("🧿".to_owned(), vec![]));
        // the bridge's own lines may stand between
        assert_eq!(
            p("hi\nSEND_FILE: a.txt\nREACT: 👍"),
            (
                "hi\nSEND_FILE: a.txt".to_owned(),
                vec![(None, "👍".to_owned())]
            )
        );
        // inside an unclosed code block
        assert_eq!(p("```\nREACT: 👍").1, vec![]);
    }

    #[test]
    fn the_prompt_lists_the_allowed_ones() {
        let p = prompt(&reaction_set());
        assert!(p.starts_with("Each message of the owner starts with its id"));
        assert!(p.contains("Telegram allows only: ") && p.ends_with('\n') && !p.contains('🖕'));
    }
}
