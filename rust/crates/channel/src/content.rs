//! What goes out: content, sent messages, the failure of a chunked send, reactions.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

use crate::error::{ChannelError, ErrorKind, HasKind};
use crate::ids::MessageRef;

/// Content to send (S16, 19.3). Claude's replies are Markdown (`bot.py:118-120`); every owner-facing line is
/// plain; the approval card is the only structured content.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Content {
    /// Markdown to show formatted. `links` false leaves `[text](url)` as written (`text.py:64`, `bot.py:970`).
    Markdown {
        /// The Markdown.
        text: String,
        /// Whether `[text](url)` becomes a link.
        links: bool,
    },
    /// Text exactly as written.
    Plain(String),
    /// The approval card (`approvals.py:86-110`): styled where the platform can, else `fallback` as plain text
    /// (`request_text(item)`, `approvals.py:64`).
    Card {
        /// The card.
        card: Card,
        /// The plain text for when the styled form is too long or refused.
        fallback: String,
    },
}

/// How risky an approval request is (`RISK_ICON`, `approvals.py:74`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RiskLevel {
    /// 🟢 `low`.
    Low,
    /// 🟡 `medium`.
    Medium,
    /// 🔴 `high`.
    High,
}

/// The approval card's fields, already validated by bot logic (`card_of`, `approvals.py:77-83`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Card {
    /// `str(item["id"])`.
    pub id: String,
    /// Who asks.
    pub who: String,
    /// What it wants.
    pub what: String,
    /// The action's details (may hold outside text: shown quoted).
    pub details: String,
    /// The risk.
    pub level: RiskLevel,
    /// `str(r)` of each risk.
    pub risks: Vec<String>,
    /// The reason the AI gave (empty is `None`, as Python's truthiness test).
    pub reason: Option<String>,
    /// What "always here" also allows (empty is `None`).
    pub grant_label: Option<String>,
}

/// A message that went out.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Sent {
    /// Where it is.
    pub at: MessageRef,
    /// The platform's echo of the text, else the chunk (`(sent or {}).get("text") or chunk`, `bot.py:983`).
    pub text: String,
}

/// A chunked send that failed part-way (S16, A2): the chunks that **did** go out and why it stopped. Bot logic
/// records `sent` in both arms, so that the social store still knows chunk 1 when chunk 2 failed
/// (`bot.py:982-983`, `engine.py:160-166`).
#[derive(Clone, Debug, PartialEq)]
pub struct SendFailed {
    /// Chunks already sent.
    pub sent: Vec<Sent>,
    /// The failure.
    pub error: ChannelError,
}

impl fmt::Display for SendFailed {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.error.fmt(f)
    }
}

impl std::error::Error for SendFailed {}

impl HasKind for SendFailed {
    fn kind(&self) -> ErrorKind {
        self.error.kind
    }
}

/// The reactions a channel offers on a message (`reactions.py:8-13`): Telegram lets a bot set one of a fixed list.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReactionSet {
    allowed: BTreeSet<String>,
    aliases: BTreeMap<String, String>,
}

impl ReactionSet {
    /// A set from the allowed emoji and the aliases (emoji that stand for an allowed one).
    #[must_use]
    pub fn new(
        allowed: impl IntoIterator<Item = String>,
        aliases: impl IntoIterator<Item = (String, String)>,
    ) -> Self {
        Self {
            allowed: allowed.into_iter().collect(),
            aliases: aliases.into_iter().collect(),
        }
    }

    /// The allowed emoji, in code point order (Python's `sorted`).
    #[must_use]
    pub fn allowed(&self) -> &BTreeSet<String> {
        &self.allowed
    }

    /// `ALIASES.get(x, x)`.
    #[must_use]
    pub fn alias<'a>(&'a self, emoji: &'a str) -> &'a str {
        self.aliases.get(emoji).map_or(emoji, String::as_str)
    }

    /// `emoji in ALLOWED`.
    #[must_use]
    pub fn allows(&self, emoji: &str) -> bool {
        self.allowed.contains(emoji)
    }
}
