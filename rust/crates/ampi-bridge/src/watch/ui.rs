//! `/watchers` and `/watcher NAME` in Telegram, with Pause / Resume / Run now / Delete buttons for the owner. Port of
//! `src/assistant_bridge/watch/tgui.py` (`WatchUI`).
//!
//! **Python behaviours kept** (docs/rust/stage2-bridge.md, section 24): `/watcher NAME` sent from a topic answers its
//! plain texts in that topic but sends the **buttons to the main chat** (`send_buttons(chat_id, ...)` has no thread);
//! the buttons of a message stay valid for one hour and only on the message they were sent with.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use channel::{ButtonPress, Choice, ChoiceId, Content, ConvKey, ConvKind, MessageId, MessageRef};
use watch_spec::py::{get, str_of, truthy};

use super::control::{list_text, show_text};
use super::engine::{Engine, LOG, chars_head, lock, req, sv};
use crate::bot::BotError;

/// `BUTTON_TTL`.
const BUTTON_TTL: f64 = 3600.0;

/// One button: the watcher, the action, the message it belongs to and when it was made.
#[derive(Debug, Clone)]
struct Button {
    name: String,
    action: String,
    message: Option<MessageId>,
    at: f64,
}

/// `WatchUI(bot, engine)`.
pub struct WatchUi {
    engine: Arc<Engine>,
    /// nonce to button.
    buttons: Mutex<HashMap<String, Button>>,
}

fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

/// `secrets.token_hex(6)`.
fn nonce() -> Result<String, BotError> {
    let bytes = crate::clock::random16().map_err(|e| BotError(e.to_string()))?;
    Ok(bytes.iter().take(6).map(|b| format!("{b:02x}")).collect())
}

impl WatchUi {
    /// For the engine of a profile.
    #[must_use]
    pub fn new(engine: Arc<Engine>) -> Arc<Self> {
        Arc::new(Self {
            engine,
            buttons: Mutex::new(HashMap::new()),
        })
    }

    /// The engine this UI shows.
    #[must_use]
    pub fn engine(&self) -> &Arc<Engine> {
        &self.engine
    }

    async fn plain(&self, key: &ConvKey, text: &str) -> Result<(), BotError> {
        self.engine
            .bot
            .send_watch_text(key, text, false, true, false)
            .await
            .map_err(BotError::from)
    }

    /// `cmd_watchers(chat_id, thread_id)`.
    ///
    /// # Errors
    /// The send failed.
    pub async fn cmd_watchers(&self, key: &ConvKey) -> Result<(), BotError> {
        let text = list_text(&self.engine).await;
        self.plain(
            key,
            &format!("Watchers\n\n{text}\n\nDetails and buttons: /watcher NAME"),
        )
        .await
    }

    /// `cmd_watcher(chat_id, thread_id, name)`.
    ///
    /// # Errors
    /// The send failed.
    pub async fn cmd_watcher(&self, key: &ConvKey, args: &str) -> Result<(), BotError> {
        let name = pytext::strs::strip(args).to_owned();
        if !watch_spec::consts::NAME_RE.is_full(&name).unwrap_or(false) {
            return self
                .plain(key, "Which one? /watcher NAME (see /watchers)")
                .await;
        }
        let text = show_text(&self.engine, Some(&name)).await;
        let w = self.engine.watcher(&name);
        let mut actions: Vec<(&str, &str)> = Vec::new();
        if let Some(w) = &w {
            actions.push(if w.status() == "active" {
                ("pause", "\u{23F8} Pause")
            } else {
                ("resume", "\u{25B6}\u{FE0F} Resume")
            });
            actions.push(("run", "\u{26A1} Run now"));
            actions.push(("delete", "\u{1F5D1} Delete"));
        }
        if actions.is_empty() {
            return self.plain(key, &text).await;
        }
        let mut row: Vec<Choice> = Vec::new();
        let mut made: Vec<(String, String)> = Vec::new();
        for (action, label) in actions {
            let n = nonce()?;
            row.push(Choice::new(format!("wt:{n}"), label.to_owned()));
            made.push((n, action.to_owned()));
        }
        // (the buttons go to the chat itself, never into a topic: `send_buttons(chat_id, text, rows)`)
        let (chat, _) = key.native();
        let main = ConvKey::from_native(chat, 0);
        let sent = self
            .engine
            .bot
            .channel()
            .send_choices(&main, Content::Plain(chars_head(&text, 3900)), &[row])
            .await
            .map_err(|e| BotError(e.to_string()))?;
        let at = now_secs();
        let mut buttons = lock(&self.buttons);
        buttons.retain(|_, v| at - v.at <= BUTTON_TTL);
        for (n, action) in made {
            // only valid on the message they were sent with
            buttons.insert(
                n,
                Button {
                    name: name.clone(),
                    action,
                    message: Some(sent.at.id),
                    at,
                },
            );
        }
        Ok(())
    }

    /// `handle_callback(cq)`: a tap on a `wt:` button. Always answers the tap.
    ///
    /// # Errors
    /// What went wrong after the tap was answered.
    pub async fn on_press(&self, press: &ButtonPress) -> Result<(), BotError> {
        let mut reply: Option<String> = None;
        let result = self.press(press, &mut reply).await;
        let _ = self
            .engine
            .bot
            .channel()
            .answer_press(&press.id, reply.as_deref())
            .await;
        result
    }

    async fn press(&self, press: &ButtonPress, reply: &mut Option<String>) -> Result<(), BotError> {
        if !press.from_owner || press.conv_kind != ConvKind::Direct {
            return Ok(());
        }
        let Some(on) = press.on else {
            return Ok(());
        };
        let nonce_text = press.choice.0.get(3..).unwrap_or("").to_owned();
        let entry = lock(&self.buttons).get(&nonce_text).cloned();
        let Some(entry) =
            entry.filter(|e| now_secs() - e.at <= BUTTON_TTL && e.message == Some(on.id))
        else {
            *reply = Some("These buttons expired; send /watcher NAME again.".to_owned());
            return Ok(());
        };
        let e = &self.engine;
        let name = entry.name.clone();
        match entry.action.as_str() {
            "pause" | "resume" => {
                let (status, done) = if entry.action == "pause" {
                    ("paused", "Paused")
                } else {
                    ("active", "Resumed")
                };
                let r = e
                    .tools(
                        req(vec![
                            ("cmd", sv("watch.status")),
                            ("name", sv(&name)),
                            ("status", sv(status)),
                        ]),
                        300.0,
                    )
                    .await;
                *reply = Some(if truthy(get(&r, "ok")) {
                    done.to_owned()
                } else {
                    format!("Failed: {}", str_of(get(&r, "error")))
                });
            }
            "run" => {
                *reply = Some(
                    e.manual(&name, "the owner (button)", true)
                        .map_err(|x| BotError(x.to_string()))?,
                );
            }
            "delete" => {
                let confirm = nonce()?;
                lock(&self.buttons).insert(
                    confirm.clone(),
                    Button {
                        name: name.clone(),
                        action: "delete!".to_owned(),
                        message: None,
                        at: now_secs(),
                    },
                );
                let owner = ConvKey::from_native(e.bot.owner_chat_id(), 0);
                let sent = e
                    .bot
                    .channel()
                    .send_choices(
                        &owner,
                        Content::Plain(format!(
                            "Delete the watcher {name}? Its grants end; its history is kept."
                        )),
                        &[vec![Choice::new(
                            format!("wt:{confirm}"),
                            "\u{1F5D1} Yes, delete".to_owned(),
                        )]],
                    )
                    .await
                    .map_err(|x| BotError(x.to_string()))?;
                lock(&self.buttons).insert(
                    confirm,
                    Button {
                        name: name.clone(),
                        action: "delete!".to_owned(),
                        message: Some(sent.at.id),
                        at: now_secs(),
                    },
                );
                *reply = Some("Confirm below".to_owned());
            }
            "delete!" => {
                let r = e
                    .tools(
                        req(vec![("cmd", sv("watch.delete")), ("name", sv(&name))]),
                        300.0,
                    )
                    .await;
                *reply = Some(if truthy(get(&r, "ok")) {
                    "Deleted".to_owned()
                } else {
                    format!("Failed: {}", str_of(get(&r, "error")))
                });
            }
            _ => {}
        }
        lock(&self.buttons).retain(|_, v| !(v.name == name && v.message == Some(on.id)));
        e.mark_dirty();
        e.sync().await;
        let shown = press.shown.as_ref().map_or("", |s| s.text.as_str());
        let text = chars_head(
            &format!("{shown}\n\n\u{2192} {}", reply.as_deref().unwrap_or("None")),
            4000,
        );
        let owner = ConvKey::from_native(e.bot.owner_chat_id(), 0);
        if let Err(x) = e
            .bot
            .channel()
            .edit(
                &MessageRef {
                    conv: owner,
                    id: on.id,
                },
                &text,
                None,
            )
            .await
        {
            log::debug!(target: LOG, "[{}] could not edit the watcher message: {x}", e.profile);
        }
        Ok(())
    }

    /// Whether this choice is one of the watchers' buttons.
    #[must_use]
    pub fn is_ours(choice: &ChoiceId) -> bool {
        choice.0.starts_with("wt:")
    }
}
