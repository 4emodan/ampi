//! [`TelegramChannel`]: the [`channel::Channel`] over the Bot API (S16, 19.4, 19.6).
//!
//! `run` is `ProfileBot.poll_forever` (`bot.py:222-246`): `getMe`, `setMyCommands` (errors ignored), then the poll loop. The
//! offset is saved **before** the event is handed over (`bot.py:238`), the event is awaited before the next update is
//! looked at, and a failed poll waits 5 s on the injected [`Clock`] and goes on (`bot.py:233-235`). The offset is kept
//! here (`update_id + 1`, `bot.py:238`); what ends Python's poller ends `run` with an error: `getMe` failing, an update
//! without an `update_id`, an [`OffsetStore`] that cannot save. Voice transcripts are not the channel's (tg-reader is the
//! owner's account, S16 19.1): it only puts a `TranscriptCtx` on each voice or video attachment.

use std::path::Path;
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

use channel::ErrorKind;
use channel::{
    Attachment, BotCommand, Cancel, Channel, ChannelError, ChannelId, Choice, Content, ConvKey,
    FormatToken, Fut, Inbox, MessageRef, PressId, ReactionSet, SendFailed, Sent,
};
use pyjson::Value as Py;
use serde_json::{Value, json};

use crate::api::{Api, Clock, POLL_SECONDS};
use crate::decode::{DecodeCtx, decode_update, update_id};
use crate::{encode, errmap, ids, reactions};

/// Where the poll offset lives (`store.get_offset` / `set_offset`, `bot.py:229, 238`).
pub trait OffsetStore: Send + Sync {
    /// The saved offset (`None` the first time).
    fn get(&self) -> Option<i64>;
    /// Saves the offset (the id of the last update plus one). An error ends `run`, as a failed `set_offset` ends
    /// Python's poller.
    ///
    /// # Errors
    /// The text of the failure.
    fn set(&self, offset: i64) -> Result<(), String>;
}

/// An offset kept in memory (tests, and the default until the store is wired).
#[derive(Default)]
pub struct MemoryOffsets(Mutex<Option<i64>>);

impl OffsetStore for MemoryOffsets {
    fn get(&self) -> Option<i64> {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn set(&self, offset: i64) -> Result<(), String> {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner) = Some(offset);
        Ok(())
    }
}

/// How the channel is set up: what the profile says (`config.py`, `bot.py:197-203`).
#[derive(Clone, Debug, Default)]
pub struct TelegramConfig {
    /// `profile.owner_ids`.
    pub owner_ids: Vec<i64>,
    /// The ids of the other profiles' bots (this bot's own id comes from the token).
    pub other_bot_ids: Vec<i64>,
}

/// The chats the tools must not write to (`telegram.protect`, `main.py:100-131`, `approvals.py:163-175`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ToolExposure {
    /// Every profile's bot id and group chat ids (sorted, no repeats); the watchers' peers are added by the wiring.
    pub ids: Vec<i64>,
    /// The ids of Ampi's own bots (`own_bots`).
    pub bots: Vec<i64>,
}

/// The Telegram channel of one bot.
pub struct TelegramChannel {
    api: Api,
    clock: Arc<dyn Clock>,
    offsets: Arc<dyn OffsetStore>,
    owner_ids: Vec<i64>,
    bot_id: Option<i64>,
    own_bot_ids: Vec<i64>,
    username: Mutex<Option<String>>,
    reactions: ReactionSet,
}

impl TelegramChannel {
    /// A channel over `api`. The token has been read once for the bot id and is not kept here.
    #[must_use]
    pub fn new(
        token: &str,
        cfg: &TelegramConfig,
        api: Api,
        clock: Arc<dyn Clock>,
        offsets: Arc<dyn OffsetStore>,
    ) -> Self {
        let bot_id = ids::bot_id_of_token(token);
        let mut own: Vec<i64> = bot_id
            .into_iter()
            .chain(cfg.other_bot_ids.iter().copied())
            .collect();
        own.sort_unstable();
        own.dedup();
        Self {
            api,
            clock,
            offsets,
            owner_ids: cfg.owner_ids.clone(),
            bot_id,
            own_bot_ids: own,
            username: Mutex::new(None),
            reactions: reactions::reaction_set(),
        }
    }

    fn ctx(&self) -> DecodeCtx {
        DecodeCtx {
            owner_ids: self.owner_ids.clone(),
            bot_id: self.bot_id,
            own_bot_ids: self.own_bot_ids.clone(),
            username: self.self_name(),
        }
    }

    /// `telegram.protect`'s ids and bots from the channel's side (`group_ids` are the profile groups').
    #[must_use]
    pub fn tool_exposure(&self, group_ids: &[i64]) -> ToolExposure {
        let mut ids: Vec<i64> = self
            .bot_id
            .into_iter()
            .chain(group_ids.iter().copied())
            .collect();
        ids.sort_unstable();
        ids.dedup();
        ToolExposure {
            ids,
            bots: self.own_bot_ids.clone(),
        }
    }

    /// Handles the updates of one `getUpdates` reply, in order (`bot.py:236-246`), and returns the new offset.
    ///
    /// Each update advances the offset (`update_id + 1`, kept here and saved **before** the event is handed over,
    /// `bot.py:237-238`); an update that decodes to nothing (a channel post, a chat that is not ours) still advances it.
    /// Python's `update["update_id"]` and `store.set_offset` raise when they fail, which ends the poller and so the
    /// bridge (`main.py:253-257`); so do these, as an error from `run`: carrying on without advancing would ask
    /// Telegram for the same updates again at once.
    ///
    /// A stop ends the batch at once: the event being handled is dropped (its offset is already saved, as when
    /// Python's poller task is cancelled in the middle of a handler) and the rest of the batch is neither handled
    /// nor acknowledged.
    async fn deliver(
        &self,
        updates: &Py,
        inbox: &Arc<dyn Inbox>,
        stop: &Cancel,
        mut offset: Option<i64>,
    ) -> Result<Option<i64>, ChannelError> {
        let Py::List(list) = updates else {
            return Ok(offset);
        };
        for update in list {
            if stop.is_cancelled() {
                return Ok(offset);
            }
            let Some(id) = update_id(update) else {
                return Err(ChannelError::new(
                    ErrorKind::Other,
                    "getUpdates",
                    "an update has no update_id",
                ));
            };
            let next = id.saturating_add(1);
            offset = Some(next);
            self.offsets.set(next).map_err(|e| {
                ChannelError::new(
                    ErrorKind::Other,
                    "getUpdates",
                    format!("the offset could not be saved: {e}"),
                )
            })?;
            for ev in decode_update(&self.ctx(), update) {
                tokio::select! {
                    () = inbox.on_event(ev) => {}
                    () = stop.cancelled() => return Ok(offset),
                }
            }
        }
        Ok(offset)
    }

    async fn poll(&self, inbox: Arc<dyn Inbox>, stop: Cancel) -> Result<(), ChannelError> {
        let me = tokio::select! {
            r = self.api.get_me() => r.map_err(|e| errmap::map(&e))?,
            () = stop.cancelled() => return Ok(()),
        };
        let name = me
            .get("username")
            .and_then(Value::as_str)
            .map(str::to_owned);
        log::info!("connected as @{}", name.as_deref().unwrap_or("None"));
        *self.username.lock().unwrap_or_else(PoisonError::into_inner) = name;
        let commands: Vec<Value> = inbox
            .commands()
            .iter()
            .map(|c: &BotCommand| json!({"command": c.command, "description": c.description}))
            .collect();
        if let Err(e) = self.api.set_my_commands(commands).await {
            log::info!("setMyCommands failed ({e}); going on");
        }
        let mut offset = self.offsets.get();
        loop {
            if stop.is_cancelled() {
                return Ok(());
            }
            let got = tokio::select! {
                r = self.api.get_updates(offset, POLL_SECONDS) => r,
                () = stop.cancelled() => return Ok(()),
            };
            match got {
                Err(e) => {
                    log::warn!("getUpdates failed: {e}");
                    tokio::select! {
                        () = self.clock.sleep(Duration::from_secs(5)) => {}
                        () = stop.cancelled() => return Ok(()),
                    }
                }
                Ok(updates) => offset = self.deliver(&updates, &inbox, &stop, offset).await?,
            }
        }
    }
}

impl Channel for TelegramChannel {
    fn id(&self) -> ChannelId {
        ChannelId("telegram")
    }

    fn self_name(&self) -> Option<String> {
        self.username
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    fn owner_conversation(&self) -> ConvKey {
        ids::from_columns(self.owner_ids.iter().copied().min().unwrap_or(0), 0)
    }

    fn reaction_set(&self) -> Option<&ReactionSet> {
        Some(&self.reactions)
    }

    fn run<'a>(&'a self, inbox: Arc<dyn Inbox>, stop: Cancel) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(self.poll(inbox, stop))
    }

    fn send_chunked<'a>(
        &'a self,
        to: &'a ConvKey,
        content: Content,
    ) -> Fut<'a, Result<Vec<Sent>, SendFailed>> {
        Box::pin(async move { encode::send_chunked(&self.api, to, &content).await })
    }

    fn send_exact<'a>(
        &'a self,
        to: &'a ConvKey,
        text: &'a str,
    ) -> Fut<'a, Result<Sent, ChannelError>> {
        Box::pin(encode::send_exact(&self.api, to, text))
    }

    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        content: Content,
        rows: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<Sent, ChannelError>> {
        Box::pin(async move { encode::send_choices(&self.api, to, &content, rows).await })
    }

    fn edit<'a>(
        &'a self,
        at: &'a MessageRef,
        text: &'a str,
        keep: Option<&'a FormatToken>,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::edit(&self.api, at, text, keep))
    }

    fn delete<'a>(&'a self, at: &'a MessageRef) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::delete(&self.api, at))
    }

    fn answer_press<'a>(
        &'a self,
        press: &'a PressId,
        text: Option<&'a str>,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::answer_press(&self.api, press.native(), text))
    }

    fn typing<'a>(&'a self, to: &'a ConvKey) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::typing(&self.api, to))
    }

    fn react<'a>(
        &'a self,
        at: &'a MessageRef,
        emoji: &'a str,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::react(&self.api, at, emoji))
    }

    fn send_file<'a>(
        &'a self,
        to: &'a ConvKey,
        path: &'a Path,
        as_photo: bool,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::send_file(&self.api, to, path, as_photo))
    }

    fn new_thread<'a>(
        &'a self,
        chat: &'a ConvKey,
        title: &'a str,
    ) -> Fut<'a, Result<ConvKey, ChannelError>> {
        Box::pin(encode::new_thread(&self.api, chat, title))
    }

    fn fetch<'a>(&'a self, a: &'a Attachment, dest: &'a Path) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(encode::fetch(&self.api, a.handle.native(), dest))
    }
}
