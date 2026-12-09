//! The channel seam of Ampi's Rust bridge (stage 2b; design `docs/rust/stage2-bridge.md`, S16 = section 19).
//!
//! Telegram is one way to talk to Ampi. Bot logic is written against this crate: neutral types ([`Inbound`],
//! [`ConvKey`], [`Content`], ...), the [`Channel`] trait, [`OwnerPort`] and a few helpers ([`fit`], [`utf16_len`],
//! [`fallback_main`]). Nothing here knows about Telegram or the network. The `testing` module (behind the `testing`
//! cargo feature, which dev-dependencies turn on, so it is not compiled into the bridge) has `FakeChannel` and the
//! conformance suite that any channel runs.
//!
//! On Telegram the outside behaviour stays byte-identical to the Python bridge; the types hold only what Python
//! reads.

pub mod channel;
pub mod content;
pub mod error;
pub mod helpers;
pub mod ids;
pub mod inbound;
pub mod owner;
#[cfg(any(test, feature = "testing"))]
pub mod testing;

pub use channel::{Cancel, CancelHandle, Channel, Fut, Inbox, cancel_pair};
pub use content::{Card, Content, ReactionSet, RiskLevel, SendFailed, Sent};
pub use error::{ChannelError, ErrorKind, HasKind};
pub use helpers::{fallback_main, fit, utf16_len};
pub use ids::{
    BotCommand, ChannelId, Choice, ChoiceId, ColumnCodec, ConvKey, MessageId, MessageRef, PressId,
};
pub use inbound::{
    Attachment, AttachmentHandle, AttachmentKind, ButtonPress, ConvKind, Conversation, FormatToken,
    Forward, ForwardOrigin, Inbound, Message, Moved, Quote, Shown, TranscriptCtx, UserRef,
};
pub use owner::OwnerPort;
