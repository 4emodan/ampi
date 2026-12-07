//! The Telegram side of sending (S16, 19.4): `Content` to Bot API calls, with the fallbacks Python has.
//!
//! * [`send_chunked`] is `bot._send_text` (`bot.py:969-983`): `split_markdown` (also for plain text), each chunk as
//!   HTML with `parse_mode HTML`; a **400** sends that chunk as plain text, any other error stops. The chunks that
//!   did go out come back even on failure (`SendFailed::sent`).
//! * [`send_exact`] is a raw `send_message` (`approvals.py:181-187`, `info_ui.py:71`): one plain message.
//! * [`send_choices`] is `send_buttons` (`approvals.py:249-261`, `permissions.py:288-298`, `info_ui.py:51`,
//!   `tgui.py:51`): one message with an inline keyboard, never split; a card goes out styled if it shows at most
//!   4,000 UTF-16 units and Telegram does not answer 400, else as its plain fallback.
//!
//! **Callback data is passed through untouched**: no runtime 64-byte check (Python has none; the nonce comes from the
//! daemon, `approvals.py:117`, and an over-long id is a 400 that becomes the "couldn't be shown" notice).

use std::path::Path;

use channel::{
    ChannelError, Choice, Content, ConvKey, ErrorKind, FormatToken, MessageId, MessageRef,
    SendFailed, Sent,
};
use serde_json::{Value, json};

use crate::api::{Api, ApiError};
use crate::card::{MAX_MESSAGE, card_html, shown_len};
use crate::errmap;
use crate::text::{markdown_to_html, split_markdown};

/// `(chat_id, thread_id)` of a key, the thread as Telegram wants it (`thread_id or None`).
fn target(to: &ConvKey) -> (i64, Option<i64>) {
    let (chat, thread) = to.native();
    (chat, Some(thread).filter(|t| *t != 0))
}

/// The [`Sent`] of a `sendMessage` reply: the message id and `(sent or {}).get("text") or chunk`.
fn sent_of(to: &ConvKey, reply: &Value, chunk: &str) -> Sent {
    let id = reply
        .get("message_id")
        .and_then(Value::as_i64)
        .unwrap_or_else(|| {
            log::warn!("sendMessage: the reply has no message_id");
            0
        });
    let echoed = reply
        .get("text")
        .and_then(Value::as_str)
        .filter(|t| !t.is_empty());
    Sent {
        at: MessageRef {
            conv: *to,
            id: MessageId::from_native(id),
        },
        text: echoed.unwrap_or(chunk).to_owned(),
    }
}

fn api_err(e: &ApiError) -> ChannelError {
    errmap::map(e)
}

/// Whether Telegram answered 400 (the only error the HTML and card fallbacks swallow).
fn is_400(e: &ApiError) -> bool {
    e.code() == Some(400)
}

/// `bot._send_text` for markdown (`markdown = true`) or plain text.
///
/// # Errors
/// [`SendFailed`] with the chunks already sent.
pub async fn send_chunked(
    api: &Api,
    to: &ConvKey,
    content: &Content,
) -> Result<Vec<Sent>, SendFailed> {
    let (text, markdown, links) = match content {
        Content::Markdown { text, links } => (text.as_str(), true, *links),
        Content::Plain(text) => (text.as_str(), false, true),
        Content::Card { fallback, .. } => (fallback.as_str(), false, true),
    };
    let (chat, thread) = target(to);
    let chunks = match split_markdown(text, crate::text::CHUNK_LIMIT) {
        Ok(c) => c,
        Err(e) => {
            return Err(SendFailed {
                sent: Vec::new(),
                error: ChannelError::new(ErrorKind::Other, "sendMessage", e.to_string()),
            });
        }
    };
    let mut sent: Vec<Sent> = Vec::new();
    for chunk in chunks {
        let mut reply: Option<Value> = None;
        if markdown {
            match markdown_to_html(&chunk, links) {
                Ok(html) => match api.send_message(chat, &html, thread, Some("HTML")).await {
                    Ok(v) => reply = Some(v),
                    Err(e) if is_400(&e) => {
                        log::info!("HTML rejected ({}), sending plain text", description(&e));
                    }
                    Err(e) => {
                        return Err(SendFailed {
                            sent,
                            error: api_err(&e),
                        });
                    }
                },
                // a pattern that gave up (not reachable in practice): the chunk goes out plain
                Err(e) => log::warn!("markdown rendering failed ({e}), sending plain text"),
            }
        }
        let reply = match reply {
            Some(v) => v,
            None => match api.send_message(chat, &chunk, thread, None).await {
                Ok(v) => v,
                Err(e) => {
                    return Err(SendFailed {
                        sent,
                        error: api_err(&e),
                    });
                }
            },
        };
        sent.push(sent_of(to, &reply, &chunk));
    }
    Ok(sent)
}

fn description(e: &ApiError) -> &str {
    match e {
        ApiError::Api { description, .. } => description,
        ApiError::Io { what, .. } => what,
        ApiError::Network { kind, .. } => kind.text(),
    }
}

/// Exactly one plain `sendMessage`.
///
/// # Errors
/// The mapped Bot API error.
pub async fn send_exact(api: &Api, to: &ConvKey, text: &str) -> Result<Sent, ChannelError> {
    let (chat, thread) = target(to);
    let reply = api
        .send_message(chat, text, thread, None)
        .await
        .map_err(|e| api_err(&e))?;
    Ok(sent_of(to, &reply, text))
}

fn keyboard(rows: &[Vec<Choice>]) -> Vec<Vec<Value>> {
    rows.iter()
        .map(|row| {
            row.iter()
                .map(|c| json!({"text": c.label, "callback_data": c.id.0}))
                .collect()
        })
        .collect()
}

/// One message with an inline keyboard.
///
/// # Errors
/// The mapped Bot API error.
pub async fn send_choices(
    api: &Api,
    to: &ConvKey,
    content: &Content,
    rows: &[Vec<Choice>],
) -> Result<Sent, ChannelError> {
    let (chat, thread) = target(to);
    let buttons = keyboard(rows);
    // (styled text, its plain fallback)
    let (styled, plain): (Option<String>, &str) = match content {
        Content::Plain(t) => (None, t),
        Content::Markdown { text, links } => (markdown_to_html(text, *links).ok(), text),
        Content::Card { card, fallback } => {
            let html = card_html(card);
            (Some(html).filter(|h| shown_len(h) <= MAX_MESSAGE), fallback)
        }
    };
    if let Some(html) = styled {
        match api
            .send_buttons(chat, &html, buttons.clone(), Some("HTML"), thread)
            .await
        {
            Ok(v) => return Ok(sent_of(to, &v, plain)),
            Err(e) if is_400(&e) => {
                log::info!(
                    "formatted message rejected ({}), sending plain text",
                    description(&e)
                );
            }
            Err(e) => return Err(api_err(&e)),
        }
    }
    let reply = api
        .send_buttons(chat, plain, buttons, None, thread)
        .await
        .map_err(|e| api_err(&e))?;
    Ok(sent_of(to, &reply, plain))
}

/// `edit_message_text`: new text, buttons removed, the formatting of `keep` (bold and blockquote entities) kept.
///
/// # Errors
/// The mapped Bot API error.
pub async fn edit(
    api: &Api,
    at: &MessageRef,
    text: &str,
    keep: Option<&FormatToken>,
) -> Result<(), ChannelError> {
    let entities: Option<Vec<Value>> = keep
        .and_then(|t| serde_json::from_str::<Value>(t.native()).ok())
        .and_then(|v| match v {
            Value::Array(a) => Some(a),
            _ => None,
        });
    api.edit_message_text(at.conv.native().0, at.id.native(), text, entities)
        .await
        .map_err(|e| api_err(&e))
}

/// `delete_message` (two attempts).
///
/// # Errors
/// The mapped Bot API error.
pub async fn delete(api: &Api, at: &MessageRef) -> Result<(), ChannelError> {
    api.delete_message(at.conv.native().0, at.id.native())
        .await
        .map_err(|e| api_err(&e))
}

/// `answer_callback_query`.
///
/// # Errors
/// The mapped Bot API error.
pub async fn answer_press(api: &Api, id: &str, text: Option<&str>) -> Result<(), ChannelError> {
    if id.is_empty() {
        // a press with no `id`: Python's `cq["id"]` raises `KeyError` and the call is skipped (`bot.py:692`)
        return Ok(());
    }
    api.answer_callback_query(id, text)
        .await
        .map_err(|e| api_err(&e))
}

/// `send_chat_action("typing")`.
///
/// # Errors
/// The mapped Bot API error.
pub async fn typing(api: &Api, to: &ConvKey) -> Result<(), ChannelError> {
    let (chat, thread) = target(to);
    api.send_chat_action(chat, "typing", thread)
        .await
        .map_err(|e| api_err(&e))
}

/// `set_message_reaction`.
///
/// # Errors
/// The mapped Bot API error.
pub async fn react(api: &Api, at: &MessageRef, emoji: &str) -> Result<(), ChannelError> {
    api.set_message_reaction(at.conv.native().0, at.id.native(), emoji)
        .await
        .map_err(|e| api_err(&e))
}

/// `send_file`.
///
/// # Errors
/// The mapped Bot API error.
pub async fn send_file(
    api: &Api,
    to: &ConvKey,
    path: &Path,
    as_photo: bool,
) -> Result<(), ChannelError> {
    let (chat, thread) = target(to);
    api.send_file(chat, path, thread, as_photo)
        .await
        .map(|_| ())
        .map_err(|e| api_err(&e))
}

/// `create_forum_topic`: the conversation of the new topic (`topic["message_thread_id"]`, `bot.py:1039`).
///
/// # Errors
/// The mapped Bot API error; `Other` if the reply has no `message_thread_id`.
pub async fn new_thread(api: &Api, chat: &ConvKey, title: &str) -> Result<ConvKey, ChannelError> {
    let chat_id = chat.native().0;
    let reply = api
        .create_forum_topic(chat_id, title)
        .await
        .map_err(|e| api_err(&e))?;
    match reply.get("message_thread_id").and_then(Value::as_i64) {
        Some(t) => Ok(ConvKey::from_native(chat_id, t)),
        None => Err(ChannelError::new(
            ErrorKind::Other,
            "createForumTopic",
            "the reply has no message_thread_id",
        )),
    }
}

/// `getFile` then `download_file` (`bot.py:916-921`): a missing `file_id` or `file_path` is Python's `KeyError`, which the
/// caller reports as "download failed", and here is an `Other` error before (or after) the one call it skips.
///
/// # Errors
/// The mapped Bot API error, or `Other` for a handle with no file id or a reply with no path.
pub async fn fetch(api: &Api, file_id: &str, dest: &Path) -> Result<(), ChannelError> {
    if file_id.is_empty() {
        return Err(ChannelError::new(
            ErrorKind::Other,
            "getFile",
            "the message has no file_id",
        ));
    }
    let info = api.get_file(file_id).await.map_err(|e| api_err(&e))?;
    let Some(path) = info.get("file_path").and_then(Value::as_str) else {
        return Err(ChannelError::new(
            ErrorKind::Other,
            "getFile",
            "the reply has no file_path",
        ));
    };
    api.download_file(path, dest).await.map_err(|e| api_err(&e))
}
