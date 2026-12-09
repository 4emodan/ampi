//! The approvals relay (`approvals.py`): shows ampi-tools' approval requests to the owner as buttons and passes the
//! answer back.
//!
//! Only this process may answer (ampi-tools checks the caller's PID). Each button carries a nonce that only this
//! process learns, and ampi-tools checks that the tap came from the very message the relay sent; a request that was
//! edited is refused here already. There is one relay, on the first profile's bot, which also gets its buttons.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use channel::{
    ButtonPress, Card, ChannelError, Choice, Content, ConvKey, ConvKind, ErrorKind, MessageRef,
    RiskLevel, SendFailed, fallback_main, fit, utf16_len,
};
use permission_mcp::pytypes::{dict_of, get, py_str, truthy};
use pyjson::{Dict, PyStr, Value};
use pytext::pyre::{Flags, PyRegex};
use pytext::strs;

use super::{Bot, BotError, Res, lock};
use crate::chatlog;
use crate::services::{ServiceError, ask};

const LOG: &str = "assistant_bridge.approvals";
/// `MAX_MESSAGE`: Telegram allows 4096 UTF-16 units; leave room.
const MAX_MESSAGE: usize = 4000;
/// `DECIDE_TIMEOUT`: running an approved batch can take a while.
const DECIDE_TIMEOUT: Duration = Duration::from_secs(900);
/// `CONFIRM_WINDOW`: seconds for the second tap on a high-risk choice.
const CONFIRM_WINDOW: f64 = 30.0;
/// `LONG_RUN`: seconds; an approved request that took longer also gets its outcome as a new message.
const LONG_RUN: f64 = 10.0;
/// `PROGRESS_AFTER`: an approved request still running by then gets a "⏳ working on it" message.
const PROGRESS_AFTER: Duration = Duration::from_secs(3);

/// `progress_text`.
fn progress_text(approval_id: i64) -> String {
    format!(
        "⏳ Request #{approval_id}: working on it now. This can take a minute or two; the result will come here."
    )
}
/// `PRIVATE_REQUEST`: `ops_checkout`'s label for `checkout.submit`.
const PRIVATE_REQUEST: &str = "Press a button on a website";
/// `PROTECT_EVERY`: seconds; also right after (re)connecting.
const PROTECT_EVERY: f64 = 300.0;
/// `ask`'s default timeout.
const ASK_DEFAULT: Duration = Duration::from_secs(300);
const ASK_SHORT: Duration = Duration::from_secs(10);

/// What the closure of `main.protected_chats` gives: the ids, and whether the list is complete.
pub type Protected = Box<dyn Fn() -> (Vec<i64>, bool) + Send + Sync>;

/// A tick failed: the tools service (it is tried again, quietly) or something unexpected (logged with its cause).
#[derive(Debug)]
pub(super) enum TickError {
    Service(ServiceError),
    /// What Python would have raised (`KeyError`, `TypeError`, ...).
    Crash(String),
}

impl From<ServiceError> for TickError {
    fn from(e: ServiceError) -> Self {
        Self::Service(e)
    }
}

/// `str(v)`.
fn s(v: &Value) -> String {
    py_str(v).to_string_lossy().into_owned()
}

/// `str(d.get(key, default))`.
fn shown_or(d: &Dict, key: &str, default: &str) -> String {
    get(d, key).map_or_else(|| default.to_owned(), s)
}

/// A sent message that has an id: a `sendMessage` reply without one is carried as id 0 by the channel, and Python
/// (`isinstance(message_id, int)`, `store.add_social_message`) records nothing for it.
pub(super) fn real_id(id: &channel::MessageId) -> Option<channel::MessageId> {
    (id.native() != 0).then_some(*id)
}

fn flag(d: &Dict, key: &str) -> bool {
    get(d, key).is_some_and(truthy)
}

fn choice_key() -> Option<&'static PyRegex> {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    RE.get_or_init(|| PyRegex::new(r"[a-z]{1,12}", Flags::NONE).ok())
        .as_ref()
}

fn is_choice_key(text: &str) -> bool {
    choice_key().is_some_and(|re| re.fullmatch(text).ok().flatten().is_some())
}

/// `choices_of`: the request's own buttons (watchers v2), if valid; else none (the default Approve / Reject).
fn choices_of(item: &Dict) -> Vec<(String, String)> {
    let Some(Value::List(raw)) = get(item, "choices") else {
        return Vec::new();
    };
    if !(1..=4).contains(&raw.len()) {
        return Vec::new();
    }
    let mut out = Vec::new();
    for c in raw {
        let Value::Dict(c) = c else {
            return Vec::new();
        };
        // `CHOICE_KEY.fullmatch(str(c.get("key", "")))`: only a string can be a key (`str()` of anything else has
        // a capital or a digit or a bracket in it)
        let key = match get(c, "key") {
            Some(Value::Str(k)) => k.to_string_lossy().into_owned(),
            _ => return Vec::new(),
        };
        let Some(Value::Str(label)) = get(c, "label") else {
            return Vec::new();
        };
        if !is_choice_key(&key) {
            return Vec::new();
        }
        out.push((key, label.to_string_lossy().chars().take(40).collect()));
    }
    out
}

/// `item["id"]` as a number. Python's would be any hashable; ampi-tools sends integers.
fn id_of(item: &Dict) -> Result<(Value, i64), TickError> {
    match get(item, "id") {
        None => Err(TickError::Crash("KeyError: 'id'".to_owned())),
        Some(v @ Value::Int(n)) => n
            .to_i64()
            .map(|i| (v.clone(), i))
            .ok_or_else(|| TickError::Crash("OverflowError: a request id too large".to_owned())),
        Some(v) => Err(TickError::Crash(format!("TypeError: request id {}", s(v)))),
    }
}

/// `request_text`.
fn request_text(item: &Dict, id: &Value) -> Result<String, TickError> {
    let head = if choices_of(item).is_empty() {
        "🔐 Approve?"
    } else {
        "🔐 Your decision"
    };
    let Some(summary) = get(item, "summary") else {
        return Err(TickError::Crash("KeyError: 'summary'".to_owned()));
    };
    let mut text = format!("{head} (request #{})\n\n{}", s(id), s(summary));
    if let Some(reason) = get(item, "reason").filter(|v| truthy(v)) {
        text.push_str(&format!("\n\nThe assistant says why: {}", s(reason)));
    }
    if let Some(label) = get(item, "grant_label").filter(|v| truthy(v)) {
        text.push_str(&format!(
            "\n\n“✅ + always here” also allows: {}.",
            s(label)
        ));
    }
    Ok(text)
}

/// `card_of`: the request's card, if it is a valid one.
fn card_of(item: &Dict, id: &Value) -> Option<Card> {
    let Some(Value::Dict(c)) = get(item, "card") else {
        return None;
    };
    let text_of = |k: &str| match get(c, k) {
        Some(Value::Str(t)) => Some(t.to_string_lossy().into_owned()),
        _ => None,
    };
    let (who, what, details, level) = (
        text_of("who")?,
        text_of("what")?,
        text_of("details")?,
        text_of("level")?,
    );
    let level = match level.as_str() {
        "low" => RiskLevel::Low,
        "medium" => RiskLevel::Medium,
        "high" => RiskLevel::High,
        _ => return None,
    };
    let Some(Value::List(risks)) = get(c, "risks") else {
        return None;
    };
    let say = |k: &str| get(item, k).filter(|v| truthy(v)).map(s);
    Some(Card {
        id: s(id),
        who,
        what,
        details,
        level,
        risks: risks.iter().map(s).collect(),
        reason: say("reason"),
        grant_label: say("grant_label"),
    })
}

/// `buttons_for`: `ap:<id>:<nonce>:<answer>`, which stays well under Telegram's 64 bytes.
fn buttons_for(item: &Dict, id: &Value) -> Vec<Vec<Choice>> {
    let id = s(id);
    let nonce = get(item, "nonce")
        .filter(|v| truthy(v))
        .map(s)
        .unwrap_or_default();
    let choices = choices_of(item);
    if !choices.is_empty() {
        // one per row, so none is tapped by mistake
        return choices
            .into_iter()
            .map(|(key, label)| vec![Choice::new(format!("ap:{id}:{nonce}:x{key}"), label)])
            .collect();
    }
    let mut rows = vec![vec![
        Choice::new(format!("ap:{id}:{nonce}:y"), "✅ Approve"),
        Choice::new(format!("ap:{id}:{nonce}:n"), "❌ Reject"),
    ]];
    if flag(item, "grant_label") {
        // its own row, so it isn't tapped by mistake
        rows.push(vec![Choice::new(
            format!("ap:{id}:{nonce}:a"),
            "✅ + always here",
        )]);
    }
    rows
}

/// `ApprovalRelay._thread`: the topic of the private chat a message belongs to; 0 for the main chat (or another
/// profile's bot).
fn thread_of(name: &str, profile: Option<&Value>, thread: Option<&Value>) -> i64 {
    let (Some(Value::Str(p)), Some(t)) = (profile, thread) else {
        return 0;
    };
    if p.to_string_lossy() != name {
        return 0;
    }
    match t {
        Value::Int(n) => n.to_i64().unwrap_or(i64::MAX).max(0),
        Value::Bool(true) => 1,
        _ => 0,
    }
}

/// `int(text)` for the text between two colons of a button: white space around it, a sign, digits (any script),
/// single underscores between digits.
fn py_int(text: &str) -> Option<i64> {
    let t = strs::strip(text);
    let (negative, digits) = match t.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, t.strip_prefix('+').unwrap_or(t)),
    };
    if digits.is_empty()
        || digits.starts_with('_')
        || digits.ends_with('_')
        || digits.contains("__")
    {
        return None;
    }
    let clean = digits.replace('_', "");
    let n = i64::try_from(watch_spec::py::int_of_digits(&clean).ok()?).ok()?;
    Some(if negative { -n } else { n })
}

/// What changes while the relay runs.
#[derive(Default)]
struct State {
    /// Requests shown already in this process (never send one twice).
    sent: HashSet<i64>,
    /// Request to the choices that need a second tap (high risk).
    confirm_keys: HashMap<i64, HashSet<String>>,
    /// `(request, choice)` to the time of the first tap.
    armed: HashMap<(i64, String), f64>,
    /// Requests approved here whose actions are being carried out now.
    running: HashSet<i64>,
    down: bool,
    protected_at: Option<f64>,
    /// Seconds the clock was moved on by (tests only: `time.monotonic()` cannot be paused).
    skew: f64,
}

/// `ApprovalRelay`.
pub struct Relay {
    socket: PathBuf,
    interval: Duration,
    protected: Option<Protected>,
    /// Every profile's bot (set by main).
    own_bots: Vec<i64>,
    start: Instant,
    state: Mutex<State>,
}

impl Relay {
    /// `ApprovalRelay(bot, socket, protected=...)` with `own_bots`.
    #[must_use]
    pub fn new(socket: PathBuf, protected: Option<Protected>, own_bots: Vec<i64>) -> Self {
        Self {
            socket,
            interval: Duration::from_secs(3),
            protected,
            own_bots,
            start: Instant::now(),
            state: Mutex::new(State::default()),
        }
    }

    /// `time.monotonic()`.
    fn clock(&self) -> f64 {
        self.start.elapsed().as_secs_f64() + lock(&self.state).skew
    }

    /// Moves the clock on (tests).
    #[cfg(test)]
    pub(super) fn advance(&self, secs: f64) {
        lock(&self.state).skew += secs;
    }

    /// Whether a request is being carried out (`approvals.running`).
    #[must_use]
    pub fn is_running(&self, id: i64) -> bool {
        lock(&self.state).running.contains(&id)
    }

    /// `run_forever`. A tick runs as its own task so that a panic in it is caught per tick (Python catches every
    /// exception per tick, `approvals.py`): it is logged as "approval relay failed" and the loop goes on.
    pub async fn run_forever(self: Arc<Self>, bot: Arc<Bot>) {
        loop {
            match self.tick_caught(&bot).await {
                Ok(()) => {
                    let was_down = std::mem::take(&mut lock(&self.state).down);
                    if was_down {
                        log::info!(target: LOG, "ampi-tools is reachable again");
                    }
                }
                Err(TickError::Service(e)) => {
                    let first = !std::mem::replace(&mut lock(&self.state).down, true);
                    if first {
                        log::info!(target: LOG, "approvals: {e} (will keep trying)");
                    }
                }
                Err(TickError::Crash(why)) => {
                    log::error!(target: LOG, "approval relay failed\n{why}");
                }
            }
            tokio::time::sleep(self.interval).await;
        }
    }

    async fn tick_caught(self: &Arc<Self>, bot: &Arc<Bot>) -> Result<(), TickError> {
        let (me, bot) = (Arc::clone(self), Arc::clone(bot));
        let task = tokio::spawn(async move { me.tick(&bot).await });
        let _abort = AbortOnDrop(task.abort_handle());
        match task.await {
            Ok(r) => r,
            Err(e) => Err(TickError::Crash(format!("{e}"))),
        }
    }

    /// `send_protected`: tells ampi-tools which chats the assistant reads itself (Telegram writes there are refused).
    async fn send_protected(&self) -> Result<(), ServiceError> {
        let Some(protected) = &self.protected else {
            return Ok(());
        };
        let now = self.clock();
        {
            let st = lock(&self.state);
            if let Some(at) = st.protected_at
                && !st.down
                && now - at < PROTECT_EVERY
            {
                return Ok(());
            }
        }
        let (ids, complete) = protected();
        let mut pairs = vec![
            ("cmd", Value::str("telegram.protect")),
            (
                "ids",
                Value::List(ids.into_iter().map(Value::int).collect()),
            ),
            ("complete", Value::Bool(complete)),
        ];
        if !self.own_bots.is_empty() {
            pairs.push((
                "bots",
                Value::List(self.own_bots.iter().copied().map(Value::int).collect()),
            ));
        }
        let resp = ask(&self.socket, &dict_of(pairs), ASK_SHORT).await?;
        if flag(&resp, "ok") {
            // Incomplete (a Telegram watcher hasn't found its chat yet): try again in a minute.
            lock(&self.state).protected_at = Some(if complete {
                now
            } else {
                now - PROTECT_EVERY + 60.0
            });
        }
        Ok(())
    }

    /// `send_notices`: reports of automatic Telegram writes etc. A notice is acknowledged only once it was really sent.
    async fn send_notices(&self, bot: &Bot, notices: &[Value]) -> Result<(), TickError> {
        for n in notices {
            let Value::Dict(n) = n else {
                return Err(TickError::Crash(
                    "AttributeError: a notice that is not a dict".to_owned(),
                ));
            };
            let text = fit(&shown_or(n, "text", ""), MAX_MESSAGE);
            let thread = thread_of(&bot.profile.name, get(n, "profile"), get(n, "thread"));
            let key = ConvKey::from_native(bot.owner_chat(), thread);
            // (only if a thread was given: a main chat that is refused is not tried twice)
            let sent = fallback_main(&key, |to| {
                let text = text.clone();
                async move { bot.channel.send_exact(&to, &text).await }
            })
            .await;
            if let Err(e) = sent {
                log::warn!(
                    target: LOG,
                    "could not send notice #{}: {e}",
                    shown_or(n, "id", "None")
                );
                return Ok(()); // try again next tick
            }
            let Some(id) = get(n, "id") else {
                return Err(TickError::Crash("KeyError: 'id'".to_owned()));
            };
            ask(
                &self.socket,
                &dict_of(vec![("cmd", Value::str("notices.ack")), ("id", id.clone())]),
                ASK_SHORT,
            )
            .await?;
        }
        Ok(())
    }

    /// `tick`.
    pub(super) async fn tick(&self, bot: &Bot) -> Result<(), TickError> {
        if let Err(e) = self.send_protected().await {
            // tried again on the next tick; approval requests never wait for it
            log::info!(target: LOG, "telegram.protect: {e}");
        }
        let resp = ask(
            &self.socket,
            &dict_of(vec![("cmd", Value::str("approvals.pending"))]),
            ASK_DEFAULT,
        )
        .await?;
        if !flag(&resp, "ok") {
            return Err(TickError::Service(ServiceError::Failed(shown_or(
                &resp,
                "error",
                "approvals.pending failed",
            ))));
        }
        match get(&resp, "notices") {
            Some(Value::List(l)) => self.send_notices(bot, l).await?,
            Some(v) if truthy(v) => {
                return Err(TickError::Crash(
                    "AttributeError: notices that are not a list".to_owned(),
                ));
            }
            _ => {}
        }
        let items: &[Value] = match get(&resp, "items") {
            None => &[],
            Some(Value::List(l)) => l,
            Some(_) => {
                return Err(TickError::Crash(
                    "TypeError: items is not iterable".to_owned(),
                ));
            }
        };
        for item in items {
            let Value::Dict(item) = item else {
                return Err(TickError::Crash(
                    "TypeError: an item that is not a dict".to_owned(),
                ));
            };
            let (id_value, id) = id_of(item)?;
            if lock(&self.state).sent.contains(&id) {
                continue;
            }
            // The summary may be up to ~3300 characters; it is never cut (ampi-tools refuses bigger ones).
            let text = request_text(item, &id_value)?;
            let rows = buttons_for(item, &id_value);
            let sent = match self.send_request(bot, item, &id_value, &text, &rows).await {
                Ok(sent) => sent,
                Err(e) => {
                    log::warn!(target: LOG, "could not send approval request #{id}: {e}");
                    if matches!(e.kind, ErrorKind::Refused | ErrorKind::Denied) {
                        // Permanent (e.g. a bad request): don't retry every 3 s; tell the owner without buttons.
                        lock(&self.state).sent.insert(id);
                        bot.notify(&format!(
                            "⚠️ Approval request #{id} couldn't be shown ({}); it was not carried out.",
                            e.description
                        ))
                        .await;
                    }
                    continue; // 429 / network: try again on the next tick
                }
            };
            lock(&self.state).sent.insert(id);
            if flag(item, "social") {
                // (a store error is raised in Python and ends this tick: "approval relay failed" in the log; the
                // request is already in `sent`, so it is not shown twice)
                bot.store
                    .add_social_message(
                        &ConvKey::from_native(bot.owner_chat(), 0),
                        real_id(&sent.at.id).as_ref(),
                        Some(if sent.text.is_empty() {
                            &text
                        } else {
                            &sent.text
                        }),
                    )
                    .map_err(|e| TickError::Crash(e.to_string()))?;
            }
            if let Some(Value::List(keys)) = get(item, "confirm_keys") {
                let keys: HashSet<String> = keys
                    .iter()
                    .filter_map(|k| match k {
                        Value::Str(t) => Some(t.to_string_lossy().into_owned()),
                        _ => None,
                    })
                    .collect();
                lock(&self.state).confirm_keys.insert(id, keys);
            }
            let notified = ask(
                &self.socket,
                &dict_of(vec![
                    ("cmd", Value::str("approvals.notified")),
                    ("id", id_value.clone()),
                    (
                        "message_id",
                        real_id(&sent.at.id).map_or(Value::Null, |m| Value::int(m.native())),
                    ),
                ]),
                ASK_DEFAULT,
            )
            .await?;
            if !flag(&notified, "ok") {
                log::warn!(
                    target: LOG,
                    "ampi-tools didn't record request #{id} as shown: {}",
                    shown_or(&notified, "error", "None")
                );
            }
        }
        Ok(())
    }

    /// `_send_request`: in its topic if it has one and that still exists, else in the main chat.
    async fn send_request(
        &self,
        bot: &Bot,
        item: &Dict,
        id: &Value,
        text: &str,
        rows: &[Vec<Choice>],
    ) -> Result<channel::Sent, ChannelError> {
        let (profile, thread) = match get(item, "where") {
            Some(Value::List(w)) if w.len() == 2 => (w.first(), w.get(1)),
            _ => (None, None),
        };
        let thread = thread_of(&bot.profile.name, profile, thread);
        let key = ConvKey::from_native(bot.owner_chat(), thread);
        let content = card_of(item, id).map_or_else(
            || Content::Plain(text.to_owned()),
            |card| Content::Card {
                card,
                fallback: text.to_owned(),
            },
        );
        // (the card's own plain-text fallback is inside each attempt: a topic that refuses the styled card first gets
        // the plain text, and only then does the request go to the main chat)
        let first = bot.channel.send_choices(&key, content.clone(), rows).await;
        match first {
            Err(e) if e.kind == ErrorKind::Refused && !key.is_main() => {
                log::info!(
                    target: LOG,
                    "request #{}: topic {} refused ({}), main chat instead",
                    s(id),
                    key.native().1,
                    e.description
                );
                bot.channel
                    .send_choices(&ConvKey::from_native(key.native().0, 0), content, rows)
                    .await
            }
            other => other,
        }
    }

    /// `answer_quietly`.
    async fn answer_quietly(bot: &Bot, press: &ButtonPress, text: Option<&str>) {
        let _ = bot.channel.answer_press(&press.id, text).await;
    }

    /// `handle_callback`: a tap on an `ap:` button.
    #[allow(clippy::too_many_lines)]
    pub async fn handle_press(&self, bot: &Bot, press: &ButtonPress) -> Res {
        if !press.from_owner {
            log::warn!(
                target: LOG,
                "approval button pressed by a stranger (id={}); ignored",
                press.from_id.as_deref().unwrap_or("None")
            );
            Self::answer_quietly(bot, press, None).await;
            return Ok(());
        }
        let owner_chat = bot.owner_chat();
        let on = match press.on {
            Some(on) if press.conv_kind == ConvKind::Direct && on.conv.native().0 == owner_chat => {
                on
            }
            _ => {
                Self::answer_quietly(bot, press, Some("Not an approval message.")).await;
                return Ok(());
            }
        };
        if press.edited {
            // The relay never edits a request before it is answered, so an edited one was tampered with.
            Self::answer_quietly(bot, press, Some("This message was changed; ignored.")).await;
            log::warn!(
                target: LOG,
                "approval button on an edited message (id={}); ignored",
                on.id
            );
            return Ok(());
        }
        let parts: Vec<&str> = press.choice.0.split(':').collect();
        let [_, raw_id, nonce, answer] = parts[..] else {
            Self::answer_quietly(bot, press, None).await;
            return Ok(());
        };
        let Some(approval_id) = py_int(raw_id) else {
            Self::answer_quietly(bot, press, None).await;
            return Ok(());
        };
        let choice = answer.strip_prefix('x');
        if choice.is_some_and(|c| !is_choice_key(c)) {
            Self::answer_quietly(bot, press, None).await;
            return Ok(());
        }
        if choice.is_none() && !["y", "a", "n"].contains(&answer) {
            // anything unexpected is ignored, never taken as an answer
            Self::answer_quietly(bot, press, None).await;
            return Ok(());
        }
        let mut confirmed = false;
        let approve;
        if let Some(choice) = choice {
            let now = self.clock();
            let needs_second = {
                let mut st = lock(&self.state);
                let armed = st.armed.get(&(approval_id, choice.to_owned())).copied();
                confirmed = armed.is_some_and(|at| now - at <= CONFIRM_WINDOW);
                if st
                    .confirm_keys
                    .get(&approval_id)
                    .is_some_and(|keys| keys.contains(choice))
                    && !confirmed
                {
                    st.armed.insert((approval_id, choice.to_owned()), now);
                    true
                } else {
                    st.armed.remove(&(approval_id, choice.to_owned()));
                    false
                }
            };
            if needs_second {
                Self::answer_quietly(
                    bot,
                    press,
                    Some(&format!(
                        "🔴 High risk: tap the same button again within {CONFIRM_WINDOW:.0} s to confirm."
                    )),
                )
                .await;
                return Ok(());
            }
            approve = choice != "reject";
        } else {
            approve = answer == "y" || answer == "a";
        }
        Self::answer_quietly(
            bot,
            press,
            Some(if approve {
                "Working on it…"
            } else {
                "Rejected"
            }),
        )
        .await;
        let mut pairs = vec![
            ("cmd", Value::str("approvals.decide")),
            ("id", Value::int(approval_id)),
            ("approve", Value::Bool(approve)),
            ("nonce", Value::str(nonce)),
            ("message_id", Value::int(on.id.native())),
            ("always", Value::Bool(answer == "a")),
        ];
        if let Some(choice) = choice {
            pairs.push(("choice", Value::str(choice)));
            pairs.push(("confirmed", Value::Bool(confirmed)));
        }
        let payload = dict_of(pairs);
        let started = self.clock();
        lock(&self.state).running.insert(approval_id);
        let progress_key = ConvKey::from_native(owner_chat, 0);
        let mut progress: Option<MessageRef> = None;
        let reply = {
            // (removed also when this task is dropped in the middle of the decision, at the shutdown)
            let _running = Running {
                state: &self.state,
                id: approval_id,
            };
            let decision = ask(&self.socket, &payload, DECIDE_TIMEOUT);
            tokio::pin!(decision);
            if approve {
                // `_progress_later`: the tap's toast is easy to miss and the card changes only at the end, so an
                // approved request still running after a few seconds says so; the message goes when it ends.
                tokio::select! {
                    r = &mut decision => r,
                    () = tokio::time::sleep(PROGRESS_AFTER) => {
                        match bot.channel.send_exact(&progress_key, &progress_text(approval_id)).await {
                            Ok(sent) => progress = Some(sent.at),
                            Err(e) => log::info!(
                                target: LOG,
                                "request #{approval_id}: progress message not sent: {e}"
                            ),
                        }
                        decision.await
                    }
                }
            } else {
                decision.await
            }
        };
        // `_end_progress`: deleted (best effort); the owner was told the result would come, so it comes as a message.
        let waited = match progress {
            Some(at) => {
                let _ = bot.channel.delete(&at).await;
                true
            }
            None => false,
        };
        let resp = match reply {
            Ok(r) => r,
            Err(ServiceError::Unavailable(_)) => {
                // Nothing was sent, so nothing happened: keep the buttons so the owner can tap again.
                bot.notify(&format!(
                    "⚠️ The tools service isn't reachable right now; request #{approval_id} is still waiting. Tap the button again in a minute."
                ))
                .await;
                return Ok(());
            }
            Err(e) => {
                let mut d = Dict::new();
                d.insert(PyStr::from("ok"), Value::Bool(false));
                d.insert(
                    PyStr::from("error"),
                    Value::str(&format!(
                        "no answer from the tools service ({e}); the outcome is unknown. Ask me to check `approvals` before trying again."
                    )),
                );
                d
            }
        };
        let took = self.clock() - started;
        if flag(&resp, "keep") {
            // Nothing happened (the owner's phone couldn't be asked): the buttons stay for another tap.
            bot.notify(&format!(
                "⚠️ Request #{approval_id}: {}",
                shown_or(&resp, "error", "not done")
            ))
            .await;
            return Ok(());
        }
        if flag(&resp, "need_confirm")
            && let Some(choice) = choice
        {
            // The relay didn't know this needs a second tap (e.g. it restarted): nothing happened yet.
            let now = self.clock();
            lock(&self.state)
                .armed
                .insert((approval_id, choice.to_owned()), now);
            bot.notify(&format!(
                "🔴 Request #{approval_id} is high risk: tap the same button again within {CONFIRM_WINDOW:.0} s to confirm."
            ))
            .await;
            return Ok(());
        }
        if flag(&resp, "ok")
            && flag(&resp, "watcher")
            && let Some(ui) = bot.extras().watch.clone()
        {
            // A watcher was turned on (or its action decided): the engine picks it up now, not in a minute.
            let engine = Arc::clone(ui.engine());
            engine.mark_dirty();
            tokio::spawn(async move { engine.sync_soon().await });
        }
        let outcome = if flag(&resp, "ok") {
            let mark = match get(&resp, "status") {
                Some(Value::Str(st)) => match st.to_string_lossy().as_ref() {
                    "done" => "✅ Done",
                    "rejected" => "❌ Rejected",
                    "failed" => "⚠️ Failed",
                    "confirming" => "👆 Waiting",
                    _ => "ℹ️",
                },
                _ => "ℹ️",
            };
            strs::strip(&format!(
                "{mark} (request #{approval_id})\n{}",
                shown_or(&resp, "text", "")
            ))
            .to_owned()
        } else {
            format!(
                "⚠️ Request #{approval_id}: {}",
                shown_or(&resp, "error", "failed")
            )
        };
        let outcome = fit(&outcome, 1500);
        let (original, token) = press
            .shown
            .as_ref()
            .map_or(("", None), |sh| (sh.text.as_str(), Some(&sh.token)));
        let text = format!(
            "{}\n\n{outcome}",
            fit(
                original,
                MAX_MESSAGE.saturating_sub(utf16_len(&outcome) + 4)
            )
        );
        let owner_key = ConvKey::from_native(owner_chat, 0);
        // A request from social mode quotes strangers (captions, names, comments): not in the logs later runs read.
        let social = flag(&resp, "social")
            || original.contains("social-mode conversation")
            || bot
                .store
                .is_social_message(&owner_key, Some(&on.id))
                .map_err(|e| BotError(e.to_string()))?;
        if social {
            // forwarded later, the answered request is recognised too
            bot.store
                .add_social_message(&owner_key, Some(&on.id), Some(&text))?;
        } else {
            let dir = chatlog::conversation_dir(&bot.profile.workspace, &owner_key, None, None);
            // What was filled in on a website is for the owner only; Ampi reads this log.
            let body = if original.contains(PRIVATE_REQUEST) {
                format!("Request #{approval_id} ({PRIVATE_REQUEST})\n\n{outcome}")
            } else {
                text.clone()
            };
            chatlog::append(&dir, "Approvals", &body, None);
        }
        // Keep the request's formatting (its text is unchanged at the front, so the positions still fit).
        let keep = token.filter(|_| text.starts_with(original));
        let at = MessageRef {
            conv: owner_key,
            id: on.id,
        };
        if bot.channel.edit(&at, &text, keep).await.is_err() {
            bot.send_plain(&owner_key, &outcome, social).await?;
            return Ok(());
        }
        if took >= LONG_RUN || waited {
            // An edit makes no sound and the request may be far up by now: the outcome comes as a message too.
            bot.send_plain(&owner_key, &outcome, social).await?;
        }
        Ok(())
    }
}

fn approval_data() -> Option<&'static PyRegex> {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    RE.get_or_init(|| PyRegex::new(r"ap:\d+:\w+:\w+", Flags::NONE).ok())
        .as_ref()
}

impl Bot {
    /// `_already_running`: a tap on a request that was approved and is being carried out does nothing; the owner is told
    /// so (not that it was ignored as possibly Ampi's own: the run itself acting on Ampi's phone would say that for
    /// every tap).
    pub(super) async fn already_running(&self, ev: &channel::Inbound) -> bool {
        let channel::Inbound::Press(press) = ev else {
            return false;
        };
        let Some(relay) = self.extras().approvals.as_ref() else {
            return false;
        };
        let data = press.choice.0.as_str();
        if approval_data().is_none_or(|re| re.fullmatch(data).ok().flatten().is_none()) {
            return false;
        }
        let digits = data.split(':').nth(1).unwrap_or("");
        if !py_int(digits).is_some_and(|id| relay.is_running(id)) {
            return false;
        }
        let _ = self
            .channel
            .answer_press(
                &press.id,
                Some(&format!(
                    "⏳ Request #{digits} is being carried out; its result will show here."
                )),
            )
            .await;
        true
    }

    /// `notify`: a short plain message to the owner's private chat.
    pub(super) async fn notify(&self, text: &str) {
        let owner = ConvKey::from_native(self.owner_chat(), 0);
        if let Err(e) = self.send_plain(&owner, text, false).await {
            log::warn!(
                target: super::LOG,
                "[{}] could not notify the owner: {e}",
                self.profile.name
            );
        }
    }

    /// `_send_text(.., markdown=False, social=..)`: a social message is remembered, so that what it quotes stays out
    /// of the runs that read the chat later.
    pub(super) async fn send_plain(
        &self,
        key: &ConvKey,
        text: &str,
        social: bool,
    ) -> Result<(), SendFailed> {
        self.send_content(key, Content::Plain(text.to_owned()), social)
            .await
    }
}

/// Aborts a task when dropped: a tick must not outlive the relay task that was aborted at the shutdown.
struct AbortOnDrop(tokio::task::AbortHandle);

impl Drop for AbortOnDrop {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// Takes a request out of `running` when dropped (the decision ended, or the task was dropped in the middle of it).
struct Running<'a> {
    state: &'a Mutex<State>,
    id: i64,
}

impl Drop for Running<'_> {
    fn drop(&mut self) {
        lock(self.state).running.remove(&self.id);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn button_numbers_are_read_as_python_reads_them() {
        assert_eq!(py_int("7"), Some(7));
        assert_eq!(py_int(" +7 "), Some(7));
        assert_eq!(py_int("-3"), Some(-3));
        assert_eq!(py_int("1_0"), Some(10));
        assert_eq!(py_int("\u{663}"), Some(3)); // an Arabic-Indic digit
        assert_eq!(py_int(""), None);
        assert_eq!(py_int("seven"), None);
        assert_eq!(py_int("_1"), None);
        assert_eq!(py_int("1__0"), None);
        assert_eq!(py_int("1_"), None);
        assert_eq!(py_int("1.5"), None);
    }

    #[test]
    fn a_topic_is_used_only_for_this_profile_and_a_positive_number() {
        let (p, t) = (Value::str("main"), Value::int(77));
        assert_eq!(thread_of("main", Some(&p), Some(&t)), 77);
        assert_eq!(thread_of("other", Some(&p), Some(&t)), 0);
        assert_eq!(thread_of("main", Some(&p), Some(&Value::int(-5))), 0);
        assert_eq!(thread_of("main", Some(&p), Some(&Value::Null)), 0);
        assert_eq!(thread_of("main", None, Some(&t)), 0);
    }

    fn item(json: &str) -> Dict {
        let parsed = pyjson::loads(json);
        match &parsed {
            Ok(Value::Dict(d)) => d.clone(),
            _ => Dict::new(),
        }
    }

    #[test]
    fn choices_are_valid_only_when_all_are() {
        let ok = item(
            r#"{"choices": [{"key": "go", "label": "Go"}, {"key": "reject", "label": "Stop"}]}"#,
        );
        assert_eq!(choices_of(&ok).len(), 2);
        for bad in [
            r#"{"choices": []}"#,
            r#"{"choices": [{"key": "Go", "label": "x"}]}"#,
            r#"{"choices": [{"key": "go", "label": 5}]}"#,
            r#"{"choices": [{"key": "toolongchoicekey", "label": "x"}]}"#,
            r#"{"choices": ["x"]}"#,
            r#"{"choices": [{"key":"a","label":"x"},{"key":"b","label":"x"},{"key":"c","label":"x"},{"key":"d","label":"x"},{"key":"e","label":"x"}]}"#,
        ] {
            assert!(choices_of(&item(bad)).is_empty(), "{bad}");
        }
        let long = item(&format!(
            r#"{{"choices": [{{"key": "go", "label": "{}"}}]}}"#,
            "é".repeat(50)
        ));
        assert_eq!(choices_of(&long)[0].1.chars().count(), 40);
    }

    #[test]
    fn the_request_text_and_buttons_follow_the_item() {
        let it = item(
            r#"{"id": 7, "nonce": "n1", "summary": "Send it", "reason": "asked", "grant_label": "mail"}"#,
        );
        let id = Value::int(7);
        assert_eq!(
            request_text(&it, &id).ok().as_deref(),
            Some(
                "🔐 Approve? (request #7)\n\nSend it\n\nThe assistant says why: asked\n\n“✅ + always here” also allows: mail."
            )
        );
        let ids: Vec<Vec<String>> = buttons_for(&it, &id)
            .iter()
            .map(|r| r.iter().map(|c| c.id.0.clone()).collect())
            .collect();
        assert_eq!(ids, vec![vec!["ap:7:n1:y", "ap:7:n1:n"], vec!["ap:7:n1:a"]]);
        assert!(request_text(&item(r#"{"id": 7}"#), &id).is_err());
    }
}
