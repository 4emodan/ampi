//! What reaches bot logic from a channel (S16, 19.3): only what Python reads of a Telegram update, as neutral types.
//! Bot logic never sees raw platform JSON.
//!
//! Field comments cite the Python line that reads the value (`src/assistant_bridge/bot.py` unless stated).

use crate::ids::{ChoiceId, ConvKey, MessageId, MessageRef, PressId};

/// Direct (a private chat) or a group; Python's `chat.type == "private"` against `group`/`supergroup`
/// (`bot.py:341-365`). Any other chat type is dropped by the channel.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ConvKind {
    /// One person and the bot.
    Direct,
    /// A group chat.
    Group,
}

/// A conversation as a message names it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Conversation {
    /// Chat and thread (`is_topic_message` decides whether there is a thread, `bot.py:377`).
    pub key: ConvKey,
    /// Direct or group.
    pub kind: ConvKind,
    /// The chat's title (`chat.get("title")`, `bot.py:398`); `None` when absent or empty, as Python's `or` does.
    pub title: Option<String>,
}

/// Who sent something, for log lines only (`bot.py:368-373`); never an input to a decision.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UserRef {
    /// A short description such as `id=12 username=abc`.
    pub label: String,
}

/// The kind of a file a message carries, in the words Python puts in its notes (`bot.py:889-926`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum AttachmentKind {
    /// `photo` (the largest size).
    Image,
    /// `document`.
    File,
    /// `voice`.
    Voice,
    /// `audio`.
    Audio,
    /// `video`.
    Video,
    /// `video_note`.
    VideoNote,
    /// `animation`.
    Animation,
}

impl AttachmentKind {
    /// The text Python uses for the kind (`image`, `file`, `voice message`, `audio`, `video`, `video message`,
    /// `animation`).
    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Image => "image",
            Self::File => "file",
            Self::Voice => "voice message",
            Self::Audio => "audio",
            Self::Video => "video",
            Self::VideoNote => "video message",
            Self::Animation => "animation",
        }
    }

    /// Whether a transcript can exist (`kind in ("voice message", "video message")`, `bot.py:923`).
    #[must_use]
    pub const fn has_transcript(self) -> bool {
        matches!(self, Self::Voice | Self::VideoNote)
    }
}

/// What a channel needs to fetch a file again (Telegram's `file_id`); opaque to bot logic. Empty when the message
/// had none (then `fetch` fails, as `obj["file_id"]` raising `KeyError` does in Python, `bot.py:916-921`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AttachmentHandle(String);

impl AttachmentHandle {
    /// Built by a channel.
    #[must_use]
    pub fn from_native(id: impl Into<String>) -> Self {
        Self(id.into())
    }

    /// Read by the channel that built it.
    #[must_use]
    pub fn native(&self) -> &str {
        &self.0
    }
}

/// One file of a message, in Python's order (photo, document, voice, audio, video, video note, animation; a GIF
/// carries both `document` and `animation`, so it is two entries).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Attachment {
    /// The kind.
    pub kind: AttachmentKind,
    /// The name: the sender's file name or, when there is none, `photo_<unique>.jpg`, `<field>_<unique><ext>` with
    /// `unique` falling back to `x` (`bot.py:894, 905`). `_safe_name` stays in bot logic.
    pub name: String,
    /// `file_size or 0` is `size.unwrap_or(0)`; `None` when absent.
    pub size: Option<u64>,
    /// `duration or 0` is `duration.unwrap_or(0)` (`bot.py:933`).
    pub duration: Option<u32>,
    /// To fetch it.
    pub handle: AttachmentHandle,
    /// What to ask for its transcript: `Some` only for a voice or video message.
    pub transcript: Option<TranscriptCtx>,
}

/// Whose words a forward carries (`bot.py:834-846`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ForwardOrigin {
    /// A user; `own_bot` when it is one of Ampi's own bots (any profile).
    User {
        /// The sender's id is in `own_bot_ids`.
        own_bot: bool,
    },
    /// A hidden user, a chat or a channel: only the text can tell whether it is Ampi's own.
    Anonymous,
    /// Anything else, or an empty origin: withheld.
    Unknown,
}

/// A forwarded message.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Forward {
    /// The prompt line `_forward_note` builds (`[Forwarded from ..]`, `bot.py:1288-1315`), including the
    /// `https://t.me/..` link; empty when Python's note is `None` (the origin was empty or null).
    pub note: String,
    /// Whose words.
    pub origin: ForwardOrigin,
}

/// One `reply_to_message`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Quote {
    /// Its id (0 if the platform sent none, which Telegram does not do).
    pub id: MessageId,
    /// Its text or caption, **not** stripped (the withheld test hashes it, `bot.py:858`).
    pub text: String,
    /// If it was itself a forward.
    pub forward: Option<Forward>,
    /// Its files, which `bot.py:879-882` downloads in protected chats.
    pub attachments: Vec<Attachment>,
    /// When it was written (`date`, for the transcript of a replied-to voice message, `bot.py:931-933`).
    pub sent_at: Option<i64>,
    /// Its chat's kind (the reply's own `chat.type`; the message's when the reply has none).
    pub conv_kind: ConvKind,
    /// The sender is this bot (`bot.py:418`).
    pub from_bot: bool,
    /// The sender is one of Ampi's own bots, any profile (`bot.py:881`).
    pub from_own_bot: bool,
    /// It is the service message that created a forum topic (`bot.py:863`).
    pub starts_topic: bool,
    /// The topic root: it created the topic, or it is a topic message whose id is the thread (`bot.py:416-417`).
    pub is_thread_root: bool,
}

/// A message to the bot.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Message {
    /// This message.
    pub at: MessageRef,
    /// Where it was written.
    pub conv: Conversation,
    /// The sender is one of the owner's accounts (`bot.py:342`).
    pub from_owner: bool,
    /// For log lines.
    pub sender: UserRef,
    /// The chat and the **raw** `message_thread_id` (or 0), whatever `is_topic_message` says (`bot.py:302`): where a
    /// note about the message goes.
    pub note_to: ConvKey,
    /// `text` or else `caption`, **not** stripped (`bot.py:382, 849`).
    pub text: String,
    /// `text` was empty and the caption was used; `bot.py:270` reads the text field only.
    pub text_is_caption: bool,
    /// `date` when it is an integer (`bot.py:283-286`).
    pub sent_at: Option<i64>,
    /// `is_from_offline` (`bot.py:287`).
    pub deferred: bool,
    /// `media_group_id`: messages of one album (`bot.py:438-440`).
    pub batch_key: Option<String>,
    /// An `@mention` of this bot or a `text_mention` of it (`bot.py:420-430`; UTF-16 offsets are handled here).
    pub mentions_me: bool,
    /// It replies to a message of this bot that is not the topic root (`bot.py:416-418`).
    pub replies_to_me: bool,
    /// The message it replies to.
    pub reply: Option<Quote>,
    /// Present when `forward_origin` is a key of the message (`bot.py:384, 412`).
    pub forward: Option<Forward>,
    /// URLs behind link text (`_hidden_links`, `bot.py:1318`), without repeats.
    pub links: Vec<String>,
    /// Prompt lines for a shared location and contact (`bot.py:871-877`), in that order.
    pub notes: Vec<String>,
    /// The files, in Python's order.
    pub attachments: Vec<Attachment>,
    /// The name of a topic this message created or renamed (`bot.py:379-381`).
    pub thread_title: Option<String>,
}

/// A group became a supergroup (`migrate_to_chat_id`, `bot.py:346-354`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Moved {
    /// The old conversation (the chat, main).
    pub from: ConvKey,
    /// The new one (the chat, main).
    pub to: ConvKey,
    /// The service message's sender is an owner account (the filters of `bot.py:240-247` see it too).
    pub from_owner: bool,
    /// `date`.
    pub sent_at: Option<i64>,
    /// `is_from_offline`.
    pub deferred: bool,
    /// Chat and raw thread, where a held-message note goes.
    pub note_to: ConvKey,
}

/// What a message showed when a button under it was pressed: the text and how it was formatted.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Shown {
    /// The message's text (`message.get("text") or ""`).
    pub text: String,
    /// To keep the formatting when the text is edited (Telegram: its bold and blockquote entities).
    pub token: FormatToken,
}

/// Opaque formatting of a shown message: Telegram's bold and blockquote entities, as JSON text. Passed back to
/// `Channel::edit` as `keep` (`approvals.py:371-374`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FormatToken(String);

impl FormatToken {
    /// Built by a channel.
    #[must_use]
    pub fn from_native(s: impl Into<String>) -> Self {
        Self(s.into())
    }

    /// Read by the channel that built it.
    #[must_use]
    pub fn native(&self) -> &str {
        &self.0
    }
}

/// A tap on a button.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ButtonPress {
    /// To answer it.
    pub id: PressId,
    /// The presser is an owner account (`approvals.py:273`).
    pub from_owner: bool,
    /// The presser's id as the platform names it, as text (`str(cq["from"]["id"])`); `None` when it gave none. Only
    /// for the log line about a stranger's tap (`permissions.py:320`).
    pub from_id: Option<String>,
    /// The kind of conversation the message with the buttons is in (anything but private is `Group`).
    pub conv_kind: ConvKind,
    /// The id of the button, as bot logic gave it (`callback_query.data`, `""` if none).
    pub choice: ChoiceId,
    /// The message the button was under; `None` when the platform did not say (`approvals.py:271-279`).
    pub on: Option<MessageRef>,
    /// What that message showed.
    pub shown: Option<Shown>,
    /// The message was edited since it was sent (`edit_date`, `approvals.py:280`).
    pub edited: bool,
}

/// An event a channel delivers.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Inbound {
    /// A message.
    Message(Box<Message>),
    /// A button press.
    Press(ButtonPress),
    /// A group upgrade.
    Moved(Moved),
}

impl Inbound {
    /// The sender is an owner account; what the pre-filters of `bot.py:240-247` ask of every event.
    #[must_use]
    pub fn from_owner(&self) -> bool {
        match self {
            Self::Message(m) => m.from_owner,
            Self::Press(p) => p.from_owner,
            Self::Moved(m) => m.from_owner,
        }
    }

    /// When it was written (messages and group upgrades only).
    #[must_use]
    pub fn sent_at(&self) -> Option<i64> {
        match self {
            Self::Message(m) => m.sent_at,
            Self::Press(_) => None,
            Self::Moved(m) => m.sent_at,
        }
    }

    /// It was queued while the sender was offline (`is_from_offline`).
    #[must_use]
    pub fn deferred(&self) -> bool {
        match self {
            Self::Message(m) => m.deferred,
            Self::Press(_) => false,
            Self::Moved(m) => m.deferred,
        }
    }

    /// Where a note about a held event goes (`bot.py:301-302`); a press is answered, not noted.
    #[must_use]
    pub fn note_to(&self) -> Option<ConvKey> {
        match self {
            Self::Message(m) => Some(m.note_to),
            Self::Press(_) => None,
            Self::Moved(m) => Some(m.note_to),
        }
    }

    /// The text field only, for the `/cancel` exemption (`bot.py:270`: `str(message.get("text") or "")`): empty for
    /// a caption, a press and a group upgrade. The caller strips it.
    #[must_use]
    pub fn cancel_text(&self) -> &str {
        match self {
            Self::Message(m) if !m.text_is_caption => &m.text,
            _ => "",
        }
    }
}

/// What bot logic needs to ask for the transcript of a voice or video message (`_transcript`, `bot.py:928-944`).
/// Asking is **bot logic's** (the owner's tg-reader account is a tool, S16 19.1); the channel only says what to ask
/// about, because only it knows the platform's words: the peer is the bot's own id in a private chat and the chat
/// otherwise.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TranscriptCtx {
    /// `peer` of the `voice` request (`bot.py:932`); `None` when the message carried no chat id.
    pub peer: Option<i64>,
    /// `date` of the message (`msg.get("date")`).
    pub date: Option<i64>,
    /// `obj.get("duration") or 0`.
    pub duration: u32,
    /// The attachment's kind (always one for which [`AttachmentKind::has_transcript`] holds).
    pub kind: AttachmentKind,
}
