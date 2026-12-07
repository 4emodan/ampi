//! Telegram's ids, and their conversion to and from the store's columns (S16, 19.7).
//!
//! `ConvKey` and `MessageId` are opaque to bot logic. This channel builds them from Telegram's integers, and the
//! store reaches them only through [`TelegramColumns`] (a [`channel::ColumnCodec`]): `(chat_id, thread_id)` and
//! `message_id` as Python's `bot.py` and `store.py` keep them. Nothing here is arithmetic on a key.

use channel::{ColumnCodec, ConvKey, MessageId};

/// The column conversion of the Telegram channel: the identity on the integers Telegram uses.
#[derive(Clone, Copy, Debug, Default)]
pub struct TelegramColumns;

impl ColumnCodec for TelegramColumns {
    fn conv_to_columns(&self, key: &ConvKey) -> (i64, i64) {
        to_columns(key)
    }

    fn conv_from_columns(&self, chat: i64, thread: i64) -> ConvKey {
        from_columns(chat, thread)
    }

    fn message_to_column(&self, id: &MessageId) -> i64 {
        message_column(id)
    }

    fn message_of_column(&self, v: i64) -> MessageId {
        message_from_column(v)
    }
}

/// `(chat_id, thread_id)` of a conversation.
#[must_use]
pub fn to_columns(key: &ConvKey) -> (i64, i64) {
    key.native()
}

/// The conversation of `(chat_id, thread_id)`.
#[must_use]
pub fn from_columns(chat: i64, thread: i64) -> ConvKey {
    ConvKey::from_native(chat, thread)
}

/// The `message_id` of a message.
#[must_use]
pub fn message_column(id: &MessageId) -> i64 {
    id.native()
}

/// The message of a `message_id`.
#[must_use]
pub fn message_from_column(v: i64) -> MessageId {
    MessageId::from_native(v)
}

/// The `topic-N` name of a thread, for chat-log directories (`chatlog.py:23`); `None` for the main conversation.
#[must_use]
pub fn thread_label(key: &ConvKey) -> Option<String> {
    key.thread_label()
}

/// The thread number of the daemon's topic scope (`topic:{profile}/{place}/{thread}`, `permissions.py:84`).
#[must_use]
pub fn scope_thread(key: &ConvKey) -> i64 {
    key.native().1
}

/// The bot's own user id from its token (`bot.py:201-203`: the part before the first `:` when it is digits). The
/// token is read here and **not** kept.
#[must_use]
pub fn bot_id_of_token(token: &str) -> Option<i64> {
    let prefix = token.split_once(':').map_or(token, |(p, _)| p);
    if !prefix.is_empty() && prefix.bytes().all(|b| b.is_ascii_digit()) {
        prefix.parse().ok()
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn columns_round_trip_including_negative_ids() {
        for (chat, thread) in [(1, 0), (-1001234567890, 0), (5, 77), (-5, -1_000_000_123)] {
            let k = from_columns(chat, thread);
            assert_eq!(to_columns(&k), (chat, thread));
            assert_eq!(
                TelegramColumns.conv_to_columns(&TelegramColumns.conv_from_columns(chat, thread)),
                (chat, thread)
            );
            assert_eq!(k.is_main(), thread == 0);
        }
        assert_eq!(message_column(&message_from_column(9)), 9);
    }

    #[test]
    fn labels_and_scope() {
        assert_eq!(thread_label(&from_columns(1, 0)), None);
        assert_eq!(
            thread_label(&from_columns(1, 12)).as_deref(),
            Some("topic-12")
        );
        assert_eq!(scope_thread(&from_columns(1, 12)), 12);
    }

    #[test]
    fn bot_id_from_the_token() {
        assert_eq!(bot_id_of_token("123456:ABC-def"), Some(123_456));
        assert_eq!(bot_id_of_token("abc:def"), None);
        assert_eq!(bot_id_of_token(""), None);
        assert_eq!(
            bot_id_of_token("987"),
            Some(987),
            "no colon: split(':', 1)[0] is the whole token"
        );
    }
}
