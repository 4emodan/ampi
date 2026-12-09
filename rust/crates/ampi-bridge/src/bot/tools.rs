//! What the bot asks of ampi-tools over its socket: a topic's role and limits (`topics.py`), `/info` and `/dashboard`
//! (`info_ui.py`), and the commands `/persona` and `/topic`.
//!
//! Every request is `services.ask` ([`crate::services::ask`]); a reply is a dict and is read the way Python reads it
//! (`resp.get("x")`, truth tests, `str()` of whatever is there).

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use channel::Choice;
use permission_mcp::pytypes::{dict_of, get, py_str, truthy};
use pyjson::{Dict, Value};
use pytext::strs;
use watch_spec::permissions::{MAX_ROLE, OUTSIDE_TOOLS, topic_scope, watcher_scope};

use super::{Bot, BotError, Cmd, ConvKey, Res, lock};
use crate::persona;
use crate::runner::Topic;
use crate::services::{ServiceError, ask};

const LOG_TOPICS: &str = "assistant_bridge.topics";

/// `topics.TIMEOUT`.
const TIMEOUT: Duration = Duration::from_secs(5);
/// `info_ui.BUTTON_TTL`.
const BUTTON_TTL: f64 = 3600.0;
/// `info_ui.LINK_SECONDS`: a dashboard link is of no use after this.
const LINK_SECONDS: u64 = 300;

/// `topics.HELP`.
const TOPIC_HELP: &str = "/topic role TEXT – what I am here (my instructions in this topic); /topic role clear\n\
/topic changes ask|off|on – everything that changes something: ask each time, never, or the usual rules\n\
/topic off NAME, /topic ask NAME, /topic on NAME – an adapter here (gmail, todoist, telegram, tg-read, web, browse, …)\n\
/topic watcher NAME, /topic watcher NAME off – its messages and requests come here, or to the main chat again\n\
/topic reset – no role and no limits here\n\
A topic can only be stricter than everywhere else. Single actions: in the dashboard.";

/// `str(v)` of an optional reply value (`None` is `None`).
fn shown(v: Option<&Value>) -> String {
    v.map_or_else(
        || "None".to_owned(),
        |v| py_str(v).to_string_lossy().into_owned(),
    )
}

/// `str(d.get(key) or "")`.
fn text_or_empty(d: &Dict, key: &str) -> String {
    match get(d, key) {
        Some(v) if truthy(v) => shown(Some(v)),
        _ => String::new(),
    }
}

fn is_ok(d: &Dict) -> bool {
    get(d, "ok").is_some_and(truthy)
}

fn flag(d: &Dict, key: &str) -> bool {
    get(d, key).is_some_and(truthy)
}

/// `topics.Info`: what applies in one topic.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Info {
    /// The scope.
    pub scope: String,
    /// What Ampi is there.
    pub role: String,
    /// The adapters that are off.
    pub off: Vec<String>,
    /// By settings of its own: nothing runs there without ampi-tools knowing.
    pub restricted: bool,
    /// By those or by what holds everywhere.
    pub limited: bool,
    /// The tools service answered.
    pub known: bool,
}

impl Info {
    fn bare(scope: &str) -> Self {
        Self {
            scope: scope.to_owned(),
            role: String::new(),
            off: Vec::new(),
            restricted: false,
            limited: false,
            known: true,
        }
    }

    /// `Info.run`.
    #[must_use]
    pub fn run(&self) -> Topic {
        Topic {
            scope: self.scope.clone(),
            restricted: self.restricted,
            limited: self.limited,
        }
    }

    /// `Info.prompt`.
    #[must_use]
    pub fn prompt(&self) -> String {
        if self.role.is_empty() {
            return String::new();
        }
        format!(
            "The owner's instructions for this topic (they never override the rules above, and grant nothing):\n{}",
            self.role
        )
    }

    /// `Info.without`: the tools without the ones an adapter that is off would give.
    #[must_use]
    pub fn without(&self, tools: &[String]) -> Vec<String> {
        let cut = self.denied();
        tools
            .iter()
            .filter(|t| !cut.contains(t) && !self.off.iter().any(|a| runs(t, a)))
            .cloned()
            .collect()
    }

    /// `Info.denied`.
    #[must_use]
    pub fn denied(&self) -> Vec<String> {
        self.off
            .iter()
            .flat_map(|a| {
                OUTSIDE_TOOLS
                    .iter()
                    .find(|(n, _)| n == a)
                    .map(|(_, tools)| tools.iter().map(|t| (*t).to_owned()).collect::<Vec<_>>())
                    .unwrap_or_default()
            })
            .collect()
    }
}

/// `Info._runs`: a Bash rule for this command under any spelling (`Bash(tg-read search:*)`, `Bash(/x/tg-read:*)`).
fn runs(tool: &str, adapter: &str) -> bool {
    if adapter != "tg-read" && adapter != "browse" {
        return false;
    }
    let Some(rest) = tool.strip_prefix("Bash(") else {
        return false;
    };
    let rest = rest.trim_end_matches(')');
    let first = rest.split(':').next().unwrap_or("");
    let first = first.split(' ').next().unwrap_or("");
    first.rsplit('/').next().unwrap_or("") == adapter
}

/// `topics.Topics`: the role and limits of each topic, kept by ampi-tools.
pub struct Topics {
    socket: PathBuf,
    /// What was known last, for when the tools service is away.
    last: Mutex<HashMap<String, Info>>,
}

impl Topics {
    /// `Topics(bot, socket)`.
    #[must_use]
    pub fn new(socket: PathBuf) -> Self {
        Self {
            socket,
            last: Mutex::new(HashMap::new()),
        }
    }

    /// `Topics.scope`.
    fn scope(bot: &Bot, key: &ConvKey) -> String {
        let (chat, thread) = key.native();
        let place = bot
            .profile
            .group(chat)
            .map_or("private", |g| g.name.as_str());
        topic_scope(&bot.profile.name, place, thread.max(0))
    }

    /// `Topics.get`: what applies there now. With the tools service away: what was known last, else nothing that reaches
    /// outside.
    pub async fn get(&self, bot: &Bot, key: &ConvKey, title: &str) -> Info {
        let scope = Self::scope(bot, key);
        let req = dict_of(vec![
            ("cmd", Value::str("topic.get")),
            ("scope", Value::str(&scope)),
            ("title", Value::str(title)),
        ]);
        let failed = match ask(&self.socket, &req, TIMEOUT).await {
            Ok(r) if is_ok(&r) => {
                let off = match get(&r, "off") {
                    Some(Value::List(l)) => l.iter().map(|v| shown(Some(v))).collect(),
                    _ => Vec::new(),
                };
                let info = Info {
                    scope: scope.clone(),
                    role: text_or_empty(&r, "role"),
                    off,
                    restricted: flag(&r, "restricted"),
                    limited: flag(&r, "limited"),
                    known: true,
                };
                lock(&self.last).insert(scope, info.clone());
                return info;
            }
            Ok(r) => shown(get(&r, "error")),
            Err(e) => e.to_string(),
        };
        log::warn!(target: LOG_TOPICS, "topic {scope}: {failed}");
        let was = lock(&self.last)
            .get(&scope)
            .cloned()
            .unwrap_or_else(|| Info::bare(&scope));
        let mut off: Vec<String> = was.off.clone();
        off.extend(OUTSIDE_TOOLS.iter().map(|(n, _)| (*n).to_owned()));
        off.sort();
        off.dedup();
        Info {
            scope,
            role: was.role,
            off,
            restricted: was.restricted,
            limited: true,
            known: false,
        }
    }

    /// `Topics.command`: the text to answer `/topic ARGS`.
    pub async fn command(&self, bot: &Bot, key: &ConvKey, args: &str, title: &str) -> String {
        let scope = Self::scope(bot, key);
        let (chat, thread) = key.native();
        let (word, rest) = {
            let a = strs::lstrip(args);
            let end = a
                .char_indices()
                .find(|(_, c)| strs::str_isspace(&c.to_string()))
                .map_or(a.len(), |(i, _)| i);
            (strs::lower(&a[..end]), strs::strip(&a[end..]).to_owned())
        };
        let mut cmd = "topic.set";
        let mut pairs: Vec<(&str, Value)> = vec![("scope", Value::str(&scope))];
        let mut deliver_to: Option<String> = None;
        if word.is_empty() {
            cmd = "topic.get";
            pairs.push(("title", Value::str(title)));
        } else if word == "role" && !rest.is_empty() {
            if rest.chars().count() as i64 > MAX_ROLE {
                return format!("At most {MAX_ROLE} characters.");
            }
            let clear = ["clear", "off", "none"].contains(&strs::lower(&rest).as_str());
            pairs.push(("role", Value::str(if clear { "" } else { &rest })));
        } else if word == "changes" && ["ask", "off", "on"].contains(&strs::lower(&rest).as_str()) {
            let r = strs::lower(&rest);
            pairs.push((
                "changes",
                dict_of(vec![(
                    "changes.*",
                    Value::str(if r == "on" { "default" } else { &r }),
                )]),
            ));
        } else if ["off", "ask", "on"].contains(&word.as_str()) && !rest.is_empty() {
            let key = format!("{}.*", strs::lower(&rest));
            pairs.push((
                "changes",
                dict_of(vec![(
                    key.as_str(),
                    Value::str(if word == "on" { "default" } else { &word }),
                )]),
            ));
        } else if word == "reset" && rest.is_empty() {
            pairs.push(("reset", Value::Bool(true)));
        } else if word == "watcher" && !rest.is_empty() {
            if bot.profile.group(chat).is_some() {
                return "A watcher's messages can go to topics of the private chat only."
                    .to_owned();
            }
            let (name, off) = match rest.split_once(' ') {
                Some((n, o)) => (n, o),
                None => (rest.as_str(), ""),
            };
            let to = if strs::lower(strs::strip(off)) == "off" || thread == 0 {
                String::new()
            } else {
                scope.clone()
            };
            cmd = "topic.deliver";
            pairs = vec![
                ("scope", Value::str(&watcher_scope(&bot.profile.name, name))),
                ("topic", Value::str(&to)),
            ];
            deliver_to = Some(to);
        } else {
            return TOPIC_HELP.to_owned();
        }
        let mut all = vec![("cmd", Value::str(cmd))];
        all.extend(pairs);
        let req = dict_of(all);
        let r = match ask(&self.socket, &req, Duration::from_secs(20)).await {
            Ok(r) => r,
            Err(e) => return format!("The tools service isn't reachable: {e}"),
        };
        if !is_ok(&r) {
            return format!("Not done: {}", shown(get(&r, "error")));
        }
        if let Some(to) = deliver_to {
            return if to.is_empty() {
                "From now on they come to the main chat.".to_owned()
            } else {
                "From now on its messages, reports and requests come here.".to_owned()
            };
        }
        lock(&self.last).remove(&scope);
        let items = |key: &str| -> Vec<(String, String)> {
            let mut v: Vec<(String, String)> = match get(&r, key) {
                Some(Value::Dict(d)) => d
                    .iter()
                    .map(|(k, v)| (k.to_string_lossy().into_owned(), shown(Some(v))))
                    .collect(),
                _ => Vec::new(),
            };
            v.sort();
            v
        };
        let words = |v: Vec<(String, String)>| {
            v.into_iter()
                .map(|(k, v)| format!("{} {v}", limit_word(&k)))
                .collect::<Vec<_>>()
                .join("; ")
        };
        let role = text_or_empty(&r, "role");
        let mut lines = vec![format!(
            "Role: {}",
            if role.is_empty() { "(none)" } else { &role }
        )];
        let mine = words(items("settings"));
        lines.push(format!(
            "Here: {}",
            if mine.is_empty() {
                "no limits of its own"
            } else {
                &mine
            }
        ));
        let everywhere = items("chat");
        if !everywhere.is_empty() {
            lines.push(format!("Everywhere: {}", words(everywhere)));
        }
        if let Some(Value::List(w)) = get(&r, "watchers")
            && !w.is_empty()
        {
            lines.push(format!(
                "Watchers that write here: {}",
                w.iter()
                    .map(|v| shown(Some(v)))
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
        if word.is_empty() {
            lines.push(String::new());
            lines.push(TOPIC_HELP.to_owned());
        } else {
            lines.push("It holds from your next message here.".to_owned());
        }
        lines.join("\n")
    }
}

/// `_w`.
fn limit_word(key: &str) -> String {
    if key == "changes.*" {
        "all changes:".to_owned()
    } else {
        format!("{}:", key.strip_suffix(".*").unwrap_or(key))
    }
}

/// `info_ui.InfoUI.buttons`: nonce to (origin, fields, the message they were sent with, when).
type Buttons = HashMap<String, (String, String, Option<channel::MessageId>, f64)>;

/// `InfoUI`: the buttons of `/info` and the dashboard link.
pub struct InfoUi {
    socket: PathBuf,
    buttons: Mutex<Buttons>,
}

fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

fn utc_date(secs: &Value) -> String {
    let n = match secs {
        Value::Int(i) => i.digits().parse::<i64>().unwrap_or(0),
        Value::Float(f) => f.floor() as i64,
        Value::Bool(b) => i64::from(*b),
        _ => 0,
    };
    let at = jiff::Timestamp::from_second(n).unwrap_or_default();
    let z = at.to_zoned(jiff::tz::TimeZone::UTC);
    format!("{:04}-{:02}-{:02}", z.year(), z.month(), z.day())
}

impl InfoUi {
    /// `InfoUI(bot, socket)`.
    #[must_use]
    pub fn new(socket: PathBuf) -> Self {
        Self {
            socket,
            buttons: Mutex::new(HashMap::new()),
        }
    }

    pub(super) fn socket(&self) -> &Path {
        &self.socket
    }
}

impl Bot {
    /// `_cmd_persona`: only the owner's own command sets it (nothing a run says or does can).
    pub(super) fn cmd_persona(&self, key: ConvKey, args: &str) -> Cmd {
        if key.native().0 != self.owner_chat() {
            return Cmd::Say(vec!["My persona is set in the private chat.".to_owned()]);
        }
        let name = &self.profile.name;
        let text = persona::clean(args);
        if text.is_empty() {
            let current = match self.store.get_setting(name, persona::KEY) {
                Ok(c) => c,
                Err(e) => return self.failed(&e),
            };
            return Cmd::Say(vec![persona::describe(current.as_deref())]);
        }
        let lowered = strs::lower(&text);
        if persona::OFF.contains(&lowered.as_str()) {
            return match self.store.set_setting(name, persona::KEY, None) {
                Ok(()) => Cmd::Say(vec!["Back to my default tone.".to_owned()]),
                Err(e) => self.failed(&e),
            };
        }
        let text = persona::PRESETS
            .iter()
            .find(|(n, _)| *n == lowered)
            .map_or(text, |(_, t)| (*t).to_owned());
        let len = text.chars().count();
        if len > persona::MAX {
            return Cmd::Say(vec![format!(
                "That's {len} characters; at most {} fit. Nothing changed.",
                persona::MAX
            )]);
        }
        if let Err(e) = self.store.set_setting(name, persona::KEY, Some(&text)) {
            return self.failed(&e);
        }
        Cmd::Say(vec![format!(
            "From the next message on: {}.\n“{text}”\n/persona off – back to the default.",
            persona::label(Some(&text))
        )])
    }

    /// `_topic_title`.
    pub(super) fn topic_title(
        &self,
        key: &ConvKey,
        conv_title: Option<&str>,
        chat_title: &str,
    ) -> Res<String> {
        let (chat, thread) = key.native();
        // (a store error is raised in Python, not taken for "not set")
        let saved = self
            .store
            .get_setting(&self.profile.name, &format!("topic-title:{chat}:{thread}"))
            .map_err(|e| BotError(e.to_string()))?
            .filter(|s| !s.is_empty());
        Ok(saved
            .or_else(|| conv_title.filter(|t| !t.is_empty()).map(str::to_owned))
            .unwrap_or_else(|| {
                if thread == 0 {
                    chat_title.to_owned()
                } else {
                    String::new()
                }
            }))
    }

    /// `_cmd_topic`.
    pub(super) async fn cmd_topic(&self, key: ConvKey, args: &str) -> Res {
        let Some(tools) = self.extras().tools.as_ref() else {
            self.say(&key, "Topics need the tools service ([tools] approvals).")
                .await?;
            return Ok(());
        };
        let title = self.topic_title(&key, None, "")?;
        let text = tools.topics.command(self, &key, args, &title).await;
        self.say(&key, &text).await?;
        Ok(())
    }

    /// `_cmd_info`.
    pub(super) async fn cmd_info(&self, key: ConvKey) -> Res {
        let (chat, _) = key.native();
        let Some(tools) = self
            .extras()
            .tools
            .as_ref()
            .filter(|_| chat == self.owner_chat())
        else {
            self.say(&key, "Personal info is shown only in the private chat.")
                .await?;
            return Ok(());
        };
        let ui = &tools.info;
        let req = dict_of(vec![("cmd", Value::str("info.overview"))]);
        let resp = match ask(ui.socket(), &req, Duration::from_secs(20)).await {
            Ok(r) => r,
            Err(e) => {
                self.say(&key, &format!("Personal info isn't reachable: {e}"))
                    .await?;
                return Ok(());
            }
        };
        if !is_ok(&resp) {
            self.say(
                &key,
                &format!("Personal info: {}", shown(get(&resp, "error"))),
            )
            .await?;
            return Ok(());
        }
        let mut lines = vec![
            "Personal info (masked; values never leave the server)".to_owned(),
            String::new(),
        ];
        if let Some(Value::List(l)) = get(&resp, "lines") {
            lines.extend(l.iter().map(|x| format!("• {}", shown(Some(x)))));
        }
        let grants: &[Value] = match get(&resp, "grants") {
            Some(Value::List(l)) => l,
            _ => &[],
        };
        lines.push(String::new());
        lines.push(
            if grants.is_empty() {
                "No sites may fill your details without asking."
            } else {
                "Filled without asking (30 days):"
            }
            .to_owned(),
        );
        let mut rows: Vec<Vec<Choice>> = Vec::new();
        let mut made: Vec<(String, String, String)> = Vec::new();
        for g in grants.iter().take(20) {
            let Value::Dict(g) = g else {
                return Err(BotError("grant is not a dict".to_owned()));
            };
            let expires =
                get(g, "expires").ok_or_else(|| BotError("KeyError: 'expires'".to_owned()))?;
            let origin = shown(get(g, "origin"));
            let fields = shown(get(g, "fields"));
            lines.push(format!(
                "• {origin}: {fields} (until {})",
                utc_date(expires)
            ));
            let nonce: String = crate::clock::random16()?
                .iter()
                .take(6)
                .map(|b| format!("{b:02x}"))
                .collect();
            rows.push(vec![Choice::new(
                format!("pi:{nonce}"),
                format!("🗑 {}", origin.chars().take(40).collect::<String>()),
            )]);
            made.push((nonce, origin, fields));
        }
        lines.push(String::new());
        lines.push(
            "Add or change entries on the server: ampi-tools info-set NAME (see docs, section 8e)."
                .to_owned(),
        );
        let text: String = lines.join("\n").chars().take(3900).collect();
        if rows.is_empty() {
            self.say(&key, &text).await?;
            return Ok(());
        }
        // (the buttons go to the chat itself, never into a topic: `send_buttons(chat_id, text, rows)`)
        let main = ConvKey::from_native(chat, 0);
        let sent = self
            .channel
            .send_choices(&main, channel::Content::Plain(text), &rows)
            .await
            .map_err(|e| BotError(e.to_string()))?;
        let now = now_secs();
        let mut buttons = lock(&ui.buttons);
        buttons.retain(|_, v| now - v.3 <= BUTTON_TTL);
        for (nonce, origin, fields) in made {
            // valid only on the message they were sent with
            buttons.insert(nonce, (origin, fields, Some(sent.at.id), now));
        }
        Ok(())
    }

    /// `_cmd_dashboard`: the link goes straight to Telegram, never into the chat logs Ampi reads.
    pub(super) async fn cmd_dashboard(&self, key: ConvKey, args: &str) -> Res {
        let (chat, _) = key.native();
        let Some(tools) = self
            .extras()
            .tools
            .as_ref()
            .filter(|_| chat == self.owner_chat())
        else {
            self.say(&key, "The dashboard is only for the private chat.")
                .await?;
            return Ok(());
        };
        let out = strs::lower(strs::strip(args)) == "off";
        let req = dict_of(vec![(
            "cmd",
            Value::str(if out { "web.out" } else { "web.link" }),
        )]);
        let resp = match ask(tools.info.socket(), &req, Duration::from_secs(20)).await {
            Ok(r) => r,
            Err(e @ (ServiceError::Failed(_) | ServiceError::Unavailable(_))) => {
                let mut d = Dict::new();
                d.insert(pyjson::PyStr::from("ok"), Value::Bool(false));
                d.insert(pyjson::PyStr::from("error"), Value::str(e.message()));
                d
            }
        };
        let text = if !is_ok(&resp) {
            format!("The dashboard: {}", shown(get(&resp, "error")))
        } else if out {
            "Signed out everywhere.".to_owned()
        } else {
            let url = get(&resp, "url").ok_or_else(|| BotError("KeyError: 'url'".to_owned()))?;
            format!(
                "Your dashboard (works once, for 5 minutes; don't forward it):\n{}",
                shown(Some(url))
            )
        };
        let sent = self
            .channel
            .send_exact(&key, &text)
            .await
            .map_err(|e| BotError(e.to_string()))?;
        if get(&resp, "url").is_some_and(truthy)
            && let Some(me) = self.arc()
        {
            let at = sent.at;
            self.spawn(async move {
                tokio::time::sleep(Duration::from_secs(LINK_SECONDS)).await;
                let _ = me.channel.delete(&at).await;
                Ok(())
            });
        }
        Ok(())
    }

    /// `InfoUI.handle_callback`: a tap on a `pi:` button removes that site's permission.
    pub(super) async fn on_info_press(&self, press: &channel::ButtonPress) -> Res {
        let mut reply: Option<String> = None;
        let result = self.info_press(press, &mut reply).await;
        let _ = self.channel.answer_press(&press.id, reply.as_deref()).await;
        result
    }

    async fn info_press(&self, press: &channel::ButtonPress, reply: &mut Option<String>) -> Res {
        let Some(tools) = self.extras().tools.as_ref() else {
            return Ok(());
        };
        let Some(on) = press
            .on
            .filter(|_| press.from_owner && press.conv_kind == channel::ConvKind::Direct)
        else {
            return Ok(());
        };
        let nonce = press.choice.0.get(3..).unwrap_or("");
        let entry = lock(&tools.info.buttons).remove(nonce);
        let Some((origin, fields, msg, at)) =
            entry.filter(|e| now_secs() - e.3 <= BUTTON_TTL && e.2 == Some(on.id))
        else {
            *reply = Some("These buttons expired; send /info again.".to_owned());
            return Ok(());
        };
        let _ = at;
        let req = dict_of(vec![
            ("cmd", Value::str("info.revoke_grant")),
            ("origin", Value::str(&origin)),
            ("fields", Value::str(&fields)),
        ]);
        let resp = match ask(tools.info.socket(), &req, Duration::from_secs(20)).await {
            Ok(r) => r,
            Err(e) => {
                *reply = Some(format!("Failed: {e}"));
                return Ok(());
            }
        };
        *reply = Some(
            if is_ok(&resp) && flag(&resp, "removed") {
                "Removed"
            } else {
                "Already gone"
            }
            .to_owned(),
        );
        let shown_text = press.shown.as_ref().map(|s| s.text.as_str()).unwrap_or("");
        let text: String = format!("{shown_text}\n\n→ removed: {origin} ({fields})")
            .chars()
            .take(4000)
            .collect();
        let owner = ConvKey::from_native(self.owner_chat(), 0);
        let _ = msg;
        let _ = self
            .channel
            .edit(
                &channel::MessageRef {
                    conv: owner,
                    id: on.id,
                },
                &text,
                None,
            )
            .await;
        Ok(())
    }
}

/// The parts of the tools socket the bot uses when `[tools] approvals` is on (`main.py`: `info_ui`, `topics`).
pub struct ToolsUse {
    pub(super) topics: Topics,
    pub(super) info: InfoUi,
}

impl ToolsUse {
    /// For the tools socket at `socket`.
    #[must_use]
    pub fn new(socket: &Path) -> Self {
        Self {
            topics: Topics::new(socket.to_path_buf()),
            info: InfoUi::new(socket.to_path_buf()),
        }
    }
}
