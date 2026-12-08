//! Telegram update JSON to the neutral [`Inbound`] (S16, 19.3): what `bot.py` reads of an update, and nothing else.
//!
//! Input is a [`pyjson::Value`] (what `json.loads` gives, S13), parsed straight from the reply bytes by
//! `Api::get_updates` (no serde in between): a number keeps Python's `int` and `float` (`str()` of a location's
//! coordinates needs that), `NaN`, `1e400` and a lone-surrogate escape are accepted as `json.loads` accepts them,
//! and the dict semantics of `msg.get(..) or {}` are the same. Only the last step loses something: the neutral
//! types hold Rust `String`s, which cannot hold a lone surrogate, so a string that has one is read with U+FFFD in
//! its place there (it never stops a batch).
//!
//! The Python it mirrors: `handle_message` (`bot.py:336-402`), `_tagged` (`409-431`), `_withheld_forward`
//! (`834-846`), `_build_prompt` (`848-887`, the location and contact lines), `_save_attachments` (`889-926`, the specs only),
//! `_forward_note` and `_hidden_links` (`1288-1325`), and `handle_callback`'s readers in `approvals.py:268-280, 350-374`.
//!
//! **Scrub** (`bot.py:337-338`): every decoded string of a **message** is passed through [`scrub_key`]; a callback never is
//! (its text is re-sent in edits).

use channel::{
    Attachment, AttachmentHandle, AttachmentKind, ButtonPress, ChoiceId, ConvKey, ConvKind,
    Conversation, FormatToken, Forward, ForwardOrigin, Inbound, Message, MessageId, MessageRef,
    Moved, PressId, Quote, Shown, TranscriptCtx, UserRef,
};
use pyjson::{Dict, PyStr, Value};
use pytext::strs;

/// Who the owner is and who this bot is: what decoding needs from the profile (`bot.py:197-203, 342`).
#[derive(Clone, Debug, Default)]
pub struct DecodeCtx {
    /// `profile.owner_ids`.
    pub owner_ids: Vec<i64>,
    /// This bot's id (`bot_id`, `None` when the token has no numeric prefix).
    pub bot_id: Option<i64>,
    /// Every Ampi bot's id, any profile (`own_bot_ids`).
    pub own_bot_ids: Vec<i64>,
    /// This bot's username from `getMe`, `None` until known.
    pub username: Option<String>,
}

/// `update["update_id"]`.
#[must_use]
pub fn update_id(update: &Value) -> Option<i64> {
    Obj::of(update).raw("update_id").and_then(as_i64)
}

/// The events of one update: the message (if truthy), then the callback query (if truthy), as the poll loop of
/// `bot.py:236-246` spawns them. A message in a chat that is neither private nor a group yields none.
#[must_use]
pub fn decode_update(ctx: &DecodeCtx, update: &Value) -> Vec<Inbound> {
    let u = Obj::of(update);
    let mut out = Vec::new();
    if let Some(m) = u.raw("message").filter(|v| truthy(v)) {
        out.extend(decode_message(ctx, m));
    }
    if let Some(c) = u.raw("callback_query").filter(|v| truthy(v)) {
        out.push(decode_callback(ctx, c));
    }
    out
}

/// `handle_message`'s reading of a message (scrubbed). `None` for a chat that is not private, group or supergroup.
#[must_use]
pub fn decode_message(ctx: &DecodeCtx, msg: &Value) -> Option<Inbound> {
    Dec { ctx, scrub: true }.message(Obj::of(msg))
}

/// `handle_callback`'s reading of a callback query (never scrubbed).
#[must_use]
pub fn decode_callback(ctx: &DecodeCtx, cq: &Value) -> Inbound {
    Dec { ctx, scrub: false }.callback(Obj::of(cq))
}

/// `DASH_KEY.sub(r"\1k=" + "x" * 43, s)` for `DASH_KEY = ([#?&])k=[A-Za-z0-9_-]{43}` (`bot.py:35`): same length.
#[must_use]
pub fn scrub_key(s: &str) -> String {
    let b = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        let hit = matches!(b.get(i), Some(b'#' | b'?' | b'&'))
            && b.get(i + 1) == Some(&b'k')
            && b.get(i + 2) == Some(&b'=')
            && b.get(i + 3..i + 46).is_some_and(|k| {
                k.iter()
                    .all(|c| c.is_ascii_alphanumeric() || *c == b'_' || *c == b'-')
            });
        if hit {
            out.extend_from_slice(&b[i..i + 3]);
            out.extend(std::iter::repeat_n(b'x', 43));
            i += 46;
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    String::from_utf8(out).unwrap_or_else(|_| s.to_owned())
}

// ------------------------------------------------------------------------------------------------ Python's dict reads

/// A dict, or nothing: `x.get(k) or {}` of Python. Everything that is not a dict reads as an empty one.
#[derive(Clone, Copy)]
struct Obj<'a>(Option<&'a Dict>);

impl<'a> Obj<'a> {
    fn of(v: &'a Value) -> Self {
        match v {
            Value::Dict(d) => Self(Some(d)),
            _ => Self(None),
        }
    }

    fn raw(self, k: &str) -> Option<&'a Value> {
        self.0.and_then(|d| d.get(&PyStr::from(k)))
    }

    /// `self.get(k) or {}`.
    fn sub(self, k: &str) -> Obj<'a> {
        self.raw(k).map_or(Self(None), Self::of)
    }

    /// `k in self`.
    fn has(self, k: &str) -> bool {
        self.0.is_some_and(|d| d.contains_key(&PyStr::from(k)))
    }

    fn truthy(self, k: &str) -> bool {
        self.raw(k).is_some_and(truthy)
    }

    fn is_empty(self) -> bool {
        self.0.is_none_or(Dict::is_empty)
    }

    /// `self.get(a) or self.get(b) or {}`.
    fn first(self, keys: &[&str]) -> Obj<'a> {
        keys.iter()
            .map(|k| self.sub(k))
            .find(|o| !o.is_empty())
            .unwrap_or(Self(None))
    }
}

/// Python truthiness of a JSON value.
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Int(i) => i.digits() != "0",
        Value::Float(f) => *f != 0.0,
        Value::Str(s) => !s.is_empty(),
        Value::List(l) => !l.is_empty(),
        Value::Dict(d) => !d.is_empty(),
        Value::Foreign(_) => true,
    }
}

/// The `int` of an integer-like value (`bool` is an `int` in Python, a whole `float` equals one).
fn as_i64(v: &Value) -> Option<i64> {
    match v {
        Value::Int(i) => i.to_i64(),
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Float(f) if f.fract() == 0.0 && f.abs() < 9.0e18 => Some(*f as i64),
        _ => None,
    }
}

/// `isinstance(v, int)` (`bool` included) as an `i64`.
fn as_int(v: Option<&Value>) -> Option<i64> {
    match v? {
        Value::Int(i) => i.to_i64(),
        Value::Bool(b) => Some(i64::from(*b)),
        _ => None,
    }
}

/// `v == n`.
fn eq_i64(v: Option<&Value>, n: i64) -> bool {
    v.and_then(as_i64) == Some(n)
}

/// `v in {ints}`.
fn member(v: Option<&Value>, set: &[i64]) -> bool {
    v.and_then(as_i64).is_some_and(|n| set.contains(&n))
}

/// Python `a == b` of two values read with `.get` (a missing key is `None`).
fn py_eq(a: Option<&Value>, b: Option<&Value>) -> bool {
    match (a.unwrap_or(&Value::Null), b.unwrap_or(&Value::Null)) {
        (Value::Null, Value::Null) => true,
        (Value::Str(x), Value::Str(y)) => x == y,
        (Value::Int(x), Value::Int(y)) => {
            x.digits() == y.digits() && x.is_negative() == y.is_negative()
        }
        (
            x @ (Value::Int(_) | Value::Bool(_) | Value::Float(_)),
            y @ (Value::Int(_) | Value::Bool(_) | Value::Float(_)),
        ) => num(x) == num(y),
        _ => false,
    }
}

fn num(v: &Value) -> Option<f64> {
    match v {
        Value::Int(i) => i.to_f64(),
        Value::Bool(b) => Some(f64::from(u8::from(*b))),
        Value::Float(f) => Some(*f),
        _ => None,
    }
}

/// `int(v or 0)`: what `_tagged` does with an entity's offset and length.
fn int_or0(v: Option<&Value>) -> i64 {
    match v {
        Some(Value::Int(i)) => {
            i.to_i64()
                .unwrap_or(if i.is_negative() { i64::MIN } else { i64::MAX })
        }
        Some(Value::Bool(b)) => i64::from(*b),
        Some(Value::Float(f)) if f.is_finite() => *f as i64,
        Some(Value::Str(s)) => s
            .as_str()
            .and_then(|t| strs::strip(t).parse().ok())
            .unwrap_or(0),
        _ => 0,
    }
}

/// `seq[start:end]` of Python for a sequence of `n` items.
fn py_slice(n: usize, start: i64, end: i64) -> (usize, usize) {
    let n = i64::try_from(n).unwrap_or(i64::MAX);
    let fix = |i: i64| {
        if i < 0 {
            (i.saturating_add(n)).max(0)
        } else {
            i.min(n)
        }
    };
    let (s, e) = (fix(start), fix(end));
    if e <= s {
        (0, 0)
    } else {
        (
            usize::try_from(s).unwrap_or(0),
            usize::try_from(e).unwrap_or(0),
        )
    }
}

/// `datetime.fromtimestamp(secs, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")`; `None` where Python raises.
fn utc_text(secs: i64) -> Option<String> {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    // civil from days (proleptic Gregorian), H. Hinnant
    let z = days.checked_add(719_468)?;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    if !(1..=9999).contains(&y) {
        return None;
    }
    Some(format!(
        "{y}-{m:02}-{d:02} {:02}:{:02} UTC",
        rem / 3600,
        rem % 3600 / 60
    ))
}

// ---------------------------------------------------------------------------------------------------------- decoding

struct Dec<'a> {
    ctx: &'a DecodeCtx,
    scrub: bool,
}

impl Dec<'_> {
    fn s(&self, p: &PyStr) -> String {
        let t = p.to_string_lossy().into_owned();
        if self.scrub { scrub_key(&t) } else { t }
    }

    /// Python `str(v)`. Containers are not read this way by `bot.py` on any field Telegram fills with one.
    fn py_str(&self, v: &Value) -> String {
        match v {
            Value::Null => "None".to_owned(),
            Value::Bool(true) => "True".to_owned(),
            Value::Bool(false) => "False".to_owned(),
            Value::Int(i) => i.to_string(),
            Value::Float(f) => pyjson::float::repr(*f),
            Value::Str(s) => self.s(s),
            other => pyjson::dumps(other, &pyjson::DumpOptions::default()).unwrap_or_default(),
        }
    }

    /// `str(o.get(k))` (`None` for a missing key).
    fn opt_str(&self, o: Obj, k: &str) -> String {
        o.raw(k)
            .map_or_else(|| "None".to_owned(), |v| self.py_str(v))
    }

    /// `o.get(k) or ""` as text.
    fn or_empty(&self, o: Obj, k: &str) -> String {
        o.raw(k)
            .filter(|v| truthy(v))
            .map(|v| self.py_str(v))
            .unwrap_or_default()
    }

    /// `(text, text was empty and the caption was used)` of `msg.get("text") or msg.get("caption") or ""`.
    fn text_of(&self, o: Obj) -> (String, bool) {
        if let Some(t) = o.raw("text").filter(|v| truthy(v)) {
            (self.py_str(t), false)
        } else if let Some(c) = o.raw("caption").filter(|v| truthy(v)) {
            (self.py_str(c), true)
        } else {
            (String::new(), false)
        }
    }

    fn message(&self, m: Obj) -> Option<Inbound> {
        let chat = m.sub("chat");
        let user = m.sub("from");
        let kind = match chat.raw("type") {
            Some(Value::Str(t)) if t.as_str() == Some("private") => ConvKind::Direct,
            Some(Value::Str(t)) if matches!(t.as_str(), Some("group" | "supergroup")) => {
                ConvKind::Group
            }
            _ => return None,
        };
        let chat_id = chat.raw("id").and_then(as_i64)?;
        let from_owner = member(user.raw("id"), &self.ctx.owner_ids);
        let raw_thread = int_or0(m.raw("message_thread_id"));
        let note_to = ConvKey::from_native(chat_id, raw_thread);
        let sent_at = as_int(m.raw("date"));
        let deferred = m.truthy("is_from_offline");
        if kind == ConvKind::Group
            && let Some(to) = m
                .raw("migrate_to_chat_id")
                .filter(|v| truthy(v))
                .and_then(as_i64)
        {
            return Some(Inbound::Moved(Moved {
                from: ConvKey::from_native(chat_id, 0),
                to: ConvKey::from_native(to, 0),
                from_owner,
                sent_at,
                deferred,
                note_to,
            }));
        }
        let thread = if m.truthy("is_topic_message") {
            raw_thread
        } else {
            0
        };
        let key = ConvKey::from_native(chat_id, thread);
        let named = m
            .first(&["forum_topic_created", "forum_topic_edited"])
            .raw("name");
        let thread_title = named.filter(|v| truthy(v)).map(|v| self.py_str(v));
        let (text, text_is_caption) = self.text_of(m);
        let reply = m.sub("reply_to_message");
        let root = self.is_root(m, reply);
        let replies_to_me = self
            .ctx
            .bot_id
            .is_some_and(|b| eq_i64(reply.sub("from").raw("id"), b))
            && !root;
        Some(Inbound::Message(Box::new(Message {
            at: MessageRef {
                conv: key,
                id: MessageId::from_native(m.raw("message_id").and_then(as_i64).unwrap_or(0)),
            },
            conv: Conversation {
                key,
                kind,
                title: Some(self.or_empty(chat, "title")).filter(|t| !t.is_empty()),
            },
            from_owner,
            sender: UserRef {
                label: format!(
                    "id={} username={}",
                    self.opt_str(user, "id"),
                    self.opt_str(user, "username")
                ),
            },
            note_to,
            text,
            text_is_caption,
            sent_at,
            deferred,
            batch_key: Some(self.or_empty(m, "media_group_id")).filter(|t| !t.is_empty()),
            mentions_me: self.mentions_me(m),
            replies_to_me,
            reply: (!reply.is_empty()).then(|| self.quote(reply, kind, root)),
            forward: self.forward(m),
            links: self.hidden_links(m),
            notes: self.notes(m),
            attachments: self.attachments(m),
            thread_title,
        })))
    }

    /// `root` of `_tagged` (`bot.py:416-417`): the reply targets the message that created the topic.
    fn is_root(&self, msg: Obj, reply: Obj) -> bool {
        reply.truthy("forum_topic_created")
            || (msg.truthy("is_topic_message")
                && py_eq(reply.raw("message_id"), msg.raw("message_thread_id")))
    }

    fn quote(&self, reply: Obj, msg_kind: ConvKind, root: bool) -> Quote {
        let from_id = reply.sub("from").raw("id");
        let conv_kind = match reply.sub("chat").raw("type") {
            Some(Value::Str(t)) if t.as_str() == Some("private") => ConvKind::Direct,
            Some(Value::Null) | None => msg_kind,
            Some(_) => ConvKind::Group,
        };
        Quote {
            id: MessageId::from_native(reply.raw("message_id").and_then(as_i64).unwrap_or(0)),
            text: self.text_of(reply).0,
            forward: self.forward(reply),
            attachments: self.attachments(reply),
            sent_at: as_int(reply.raw("date")),
            conv_kind,
            from_bot: self.ctx.bot_id.is_some_and(|b| eq_i64(from_id, b)),
            from_own_bot: member(from_id, &self.ctx.own_bot_ids),
            starts_topic: reply.truthy("forum_topic_created"),
            is_thread_root: root,
        }
    }

    /// `_tagged` without the forward test (`bot.py:421-430`): a mention of this bot, in text or caption.
    fn mentions_me(&self, m: Obj) -> bool {
        for (field, entities) in [("text", "entities"), ("caption", "caption_entities")] {
            let units: Vec<u16> = self.or_empty(m, field).encode_utf16().collect();
            let Some(Value::List(list)) = m.raw(entities) else {
                continue;
            };
            for e in list {
                let e = Obj::of(e);
                let kind = match e.raw("type") {
                    Some(Value::Str(t)) => t.as_str(),
                    _ => None,
                };
                if kind == Some("text_mention")
                    && let Some(b) = self.ctx.bot_id
                    && eq_i64(e.sub("user").raw("id"), b)
                {
                    return true;
                }
                if kind == Some("mention")
                    && let Some(me) = self.ctx.username.as_deref().filter(|u| !u.is_empty())
                {
                    // offsets count UTF-16 units; Python slices the UTF-16 bytes at 2*offset
                    let at = int_or0(e.raw("offset"));
                    let len = int_or0(e.raw("length"));
                    let (s, t) = py_slice(units.len(), at, at.saturating_add(len));
                    let name = String::from_utf16_lossy(&units[s..t]);
                    if strs::lower(&name) == format!("@{}", strs::lower(me)) {
                        return true;
                    }
                }
            }
        }
        false
    }

    /// `_hidden_links` (`bot.py:1318-1325`).
    fn hidden_links(&self, m: Obj) -> Vec<String> {
        let mut urls: Vec<String> = Vec::new();
        for field in ["entities", "caption_entities"] {
            let Some(Value::List(list)) = m.raw(field) else {
                continue;
            };
            for e in list {
                let e = Obj::of(e);
                let is_link =
                    matches!(e.raw("type"), Some(Value::Str(t)) if t.as_str() == Some("text_link"));
                if is_link
                    && let Some(Value::Str(u)) = e.raw("url")
                    && !u.is_empty()
                {
                    let u = self.s(u);
                    if !urls.contains(&u) {
                        urls.push(u);
                    }
                }
            }
        }
        urls
    }

    /// `_forward_note` and the origin (`bot.py:834-846, 1288-1315`). `Some` iff `"forward_origin" in msg`.
    fn forward(&self, m: Obj) -> Option<Forward> {
        if !m.has("forward_origin") {
            return None;
        }
        let origin = m.sub("forward_origin");
        let kind = match origin.raw("type") {
            Some(Value::Str(t)) => t.as_str(),
            _ => None,
        };
        let who = origin.sub("sender_user");
        let class = match kind {
            _ if origin.is_empty() => ForwardOrigin::Unknown,
            Some("user") => ForwardOrigin::User {
                own_bot: member(who.raw("id"), &self.ctx.own_bot_ids),
            },
            Some("hidden_user" | "chat" | "channel") => ForwardOrigin::Anonymous,
            _ => ForwardOrigin::Unknown,
        };
        Some(Forward {
            note: if origin.is_empty() {
                String::new()
            } else {
                self.forward_note(origin, kind)
            },
            origin: class,
        })
    }

    fn forward_note(&self, origin: Obj, kind: Option<&str>) -> String {
        let mut link = String::new();
        let source = match kind {
            Some("user") => {
                let u = origin.sub("sender_user");
                let names: Vec<String> = ["first_name", "last_name"]
                    .iter()
                    .filter_map(|k| u.raw(k).filter(|v| truthy(v)).map(|v| self.py_str(v)))
                    .collect();
                let mut s = if names.is_empty() {
                    "a user".to_owned()
                } else {
                    names.join(" ")
                };
                if u.truthy("username") {
                    s.push_str(&format!(" (@{})", self.or_empty(u, "username")));
                }
                s
            }
            Some("hidden_user") => {
                let n = self.or_empty(origin, "sender_user_name");
                if n.is_empty() { "a user".to_owned() } else { n }
            }
            Some("chat" | "channel") => {
                let c = origin.first(&["chat", "sender_chat"]);
                let title = self.or_empty(c, "title");
                let mut s = if title.is_empty() {
                    "a chat".to_owned()
                } else {
                    title
                };
                if c.truthy("username") {
                    let un = self.or_empty(c, "username");
                    s.push_str(&format!(" (@{un})"));
                    if origin.truthy("message_id") {
                        link = format!(
                            ", https://t.me/{un}/{}",
                            self.or_empty(origin, "message_id")
                        );
                    }
                }
                s
            }
            _ => "somewhere".to_owned(),
        };
        let when = as_int(origin.raw("date"))
            .and_then(utc_text)
            .map(|t| format!(", originally posted {t}"))
            .unwrap_or_default();
        format!("[Forwarded from {source}{when}{link}]")
    }

    /// The location and contact lines of `_build_prompt` (`bot.py:871-877`).
    fn notes(&self, m: Obj) -> Vec<String> {
        let mut out = Vec::new();
        let loc = m.sub("location");
        if !loc.is_empty() {
            out.push(format!(
                "[Shared location: {}, {}]",
                self.opt_str(loc, "latitude"),
                self.opt_str(loc, "longitude")
            ));
        }
        let c = m.sub("contact");
        if !c.is_empty() {
            let name: Vec<String> = ["first_name", "last_name"]
                .iter()
                .filter_map(|k| c.raw(k).filter(|v| truthy(v)).map(|v| self.py_str(v)))
                .collect();
            out.push(format!(
                "[Shared contact: {}, {}]",
                name.join(" "),
                self.opt_str(c, "phone_number")
            ));
        }
        out
    }

    /// The specs of `_save_attachments` (`bot.py:889-906`), in its order. A GIF has `document` and `animation`: two.
    fn attachments(&self, m: Obj) -> Vec<Attachment> {
        let mut out = Vec::new();
        if let Some(Value::List(photos)) = m.raw("photo")
            && let Some(last) = photos.last()
        {
            let p = Obj::of(last);
            let name = format!("photo_{}.jpg", self.unique(p));
            out.push(self.attachment(m, AttachmentKind::Image, name, p));
        }
        for (field, kind, ext) in [
            ("document", AttachmentKind::File, ""),
            ("voice", AttachmentKind::Voice, ".ogg"),
            ("audio", AttachmentKind::Audio, ".mp3"),
            ("video", AttachmentKind::Video, ".mp4"),
            ("video_note", AttachmentKind::VideoNote, ".mp4"),
            ("animation", AttachmentKind::Animation, ".mp4"),
        ] {
            let obj = m.sub(field);
            if obj.is_empty() {
                continue;
            }
            let given = self.or_empty(obj, "file_name");
            let name = if given.is_empty() {
                format!("{field}_{}{ext}", self.unique(obj))
            } else {
                given
            };
            out.push(self.attachment(m, kind, name, obj));
        }
        out
    }

    /// `obj.get('file_unique_id', 'x')`.
    fn unique(&self, o: Obj) -> String {
        o.raw("file_unique_id")
            .map_or_else(|| "x".to_owned(), |v| self.py_str(v))
    }

    /// One attachment of message `m`. A voice or video message also carries the `TranscriptCtx` of `_transcript`
    /// (`bot.py:928-933`): `peer` is the bot's own id in a private chat and the chat's id otherwise.
    fn attachment(&self, m: Obj, kind: AttachmentKind, name: String, o: Obj) -> Attachment {
        let count = |k: &str| {
            o.raw(k)
                .filter(|v| truthy(v))
                .and_then(num)
                .map(|f| f.max(0.0))
        };
        let transcript = kind.has_transcript().then(|| {
            let chat = m.sub("chat");
            let private =
                matches!(chat.raw("type"), Some(Value::Str(t)) if t.as_str() == Some("private"));
            TranscriptCtx {
                peer: if private {
                    self.ctx.bot_id
                } else {
                    chat.raw("id").and_then(as_i64)
                },
                date: as_int(m.raw("date")),
                duration: count("duration").map_or(0, |f| f as u32),
                kind,
            }
        });
        Attachment {
            kind,
            name,
            size: count("file_size").map(|f| f as u64),
            duration: count("duration").map(|f| f as u32),
            transcript,
            handle: AttachmentHandle::from_native(match o.raw("file_id") {
                Some(Value::Str(s)) => self.s(s),
                _ => String::new(),
            }),
        }
    }

    fn callback(&self, cq: Obj) -> Inbound {
        let message = cq.sub("message");
        let chat = message.sub("chat");
        let private =
            matches!(chat.raw("type"), Some(Value::Str(t)) if t.as_str() == Some("private"));
        let on = (!message.is_empty()).then(|| MessageRef {
            conv: ConvKey::from_native(chat.raw("id").and_then(as_i64).unwrap_or(0), 0),
            id: MessageId::from_native(message.raw("message_id").and_then(as_i64).unwrap_or(0)),
        });
        let shown = (!message.is_empty()).then(|| {
            let kept: Vec<Value> = match message.raw("entities") {
                Some(Value::List(l)) => l
                    .iter()
                    .filter(|e| {
                        matches!(Obj::of(e).raw("type"),
                            Some(Value::Str(t)) if matches!(t.as_str(), Some("bold" | "blockquote")))
                    })
                    .filter(|e| matches!(e, Value::Dict(_)))
                    .cloned()
                    .collect(),
                _ => Vec::new(),
            };
            Shown {
                text: self.or_empty(message, "text"),
                token: FormatToken::from_native(
                    pyjson::dumps(&Value::List(kept), &pyjson::DumpOptions::default()).unwrap_or_default(),
                ),
            }
        });
        Inbound::Press(ButtonPress {
            id: PressId::from_native(self.or_empty(cq, "id")),
            from_owner: member(cq.sub("from").raw("id"), &self.ctx.owner_ids),
            from_id: cq.sub("from").raw("id").map(|v| self.py_str(v)),
            conv_kind: if private {
                ConvKind::Direct
            } else {
                ConvKind::Group
            },
            choice: ChoiceId(self.or_empty(cq, "data")),
            on,
            shown,
            edited: message.truthy("edit_date"),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn j(text: &str) -> Value {
        pyjson::loads(text).unwrap_or(Value::Null)
    }

    #[test]
    fn scrub_replaces_the_key_with_the_same_length() {
        let key = "A".repeat(43);
        for lead in ["?", "#", "&"] {
            let s = format!("see {lead}k={key} end");
            assert_eq!(scrub_key(&s), format!("see {lead}k={} end", "x".repeat(43)));
        }
        let short = format!("?k={}", "A".repeat(42));
        assert_eq!(scrub_key(&short), short, "42 characters is not a key");
        let long = format!("?k={}", "A".repeat(50));
        assert_eq!(
            scrub_key(&long),
            format!("?k={}{}", "x".repeat(43), "A".repeat(7))
        );
        assert_eq!(
            scrub_key(&format!("k={key}")),
            format!("k={key}"),
            "needs a #, ? or & before"
        );
        assert_eq!(
            scrub_key(&format!("&k={key}&k={key}")).matches('x').count(),
            86
        );
    }

    #[test]
    fn utc_text_matches_strftime() {
        assert_eq!(
            utc_text(1_699_996_400).as_deref(),
            Some("2023-11-14 21:13 UTC")
        );
        assert_eq!(utc_text(0).as_deref(), Some("1970-01-01 00:00 UTC"));
        assert_eq!(utc_text(-1).as_deref(), Some("1969-12-31 23:59 UTC"));
        assert_eq!(
            utc_text(253_402_300_799).as_deref(),
            Some("9999-12-31 23:59 UTC")
        );
        assert_eq!(utc_text(253_402_300_800), None);
    }

    #[test]
    fn python_slices() {
        assert_eq!(py_slice(10, 2, 5), (2, 5));
        assert_eq!(py_slice(10, -3, 100), (7, 10));
        assert_eq!(py_slice(10, -2, 8), (0, 0));
        assert_eq!(py_slice(10, 20, 30), (0, 0));
    }

    #[test]
    fn a_private_message_decodes() {
        let ctx = DecodeCtx {
            owner_ids: vec![42],
            bot_id: Some(777),
            own_bot_ids: vec![777],
            username: Some("test_bot".into()),
        };
        let u = j(
            r#"{"update_id":5,"message":{"message_id":9,"date":1700000000,"chat":{"id":42,"type":"private"},
            "from":{"id":42},"text":"hi @Test_Bot","entities":[{"type":"mention","offset":3,"length":9}]}}"#,
        );
        assert_eq!(update_id(&u), Some(5));
        let events = decode_update(&ctx, &u);
        let [Inbound::Message(m)] = events.as_slice() else {
            panic!("{events:?}")
        };
        assert!(m.from_owner && m.mentions_me && !m.replies_to_me);
        assert_eq!(m.at.conv.native(), (42, 0));
        assert_eq!(m.sent_at, Some(1_700_000_000));
    }

    #[test]
    fn other_chat_types_are_dropped_and_callbacks_are_not_scrubbed() {
        let ctx = DecodeCtx {
            owner_ids: vec![42],
            ..DecodeCtx::default()
        };
        assert!(
            decode_update(
                &ctx,
                &j(r#"{"message":{"chat":{"id":1,"type":"channel"},"text":"x"}}"#)
            )
            .is_empty()
        );
        let key = "B".repeat(43);
        let u = j(&format!(
            r#"{{"callback_query":{{"id":"c","from":{{"id":42}},"data":"d","message":{{"message_id":3,"chat":{{"id":42,"type":"private"}},"text":"?k={key}"}}}}}}"#
        ));
        let events = decode_update(&ctx, &u);
        let [Inbound::Press(p)] = events.as_slice() else {
            panic!("{events:?}")
        };
        assert_eq!(
            p.shown.as_ref().map(|s| s.text.clone()),
            Some(format!("?k={key}"))
        );
        assert!(p.from_owner);
        let m = j(&format!(
            r#"{{"message":{{"chat":{{"id":42,"type":"private"}},"from":{{"id":42}},"text":"?k={key}"}}}}"#
        ));
        let events = decode_update(&ctx, &m);
        let [Inbound::Message(msg)] = events.as_slice() else {
            panic!("{events:?}")
        };
        assert_eq!(msg.text, format!("?k={}", "x".repeat(43)));
    }
}
