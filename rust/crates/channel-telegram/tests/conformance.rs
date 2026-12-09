//! The conformance suite of `channel` run against the Telegram channel, over the real hyper client and an in-process
//! fake Bot API (S16, 19.8). The same suite passes on `FakeChannel` in the `channel` crate.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

mod support;

use std::sync::Arc;

use channel::testing::conformance::{self, Rig};
use channel::testing::{Delivered, EventLog};
use channel::{
    BotCommand, Cancel, CancelHandle, Channel, Choice, ConvKey, Inbound, MessageId, MessageRef,
    cancel_pair,
};
use channel_telegram::api::{Api, HyperHttp, Roots, TokioClock};
use channel_telegram::channel::{MemoryOffsets, OffsetStore, TelegramChannel, TelegramConfig};
use channel_telegram::text::CHUNK_LIMIT;
use support::{FakeBot, TOKEN};

const CA: &[u8] = include_bytes!("fixtures/ca.pem");

pub struct TelegramRig {
    bot: FakeBot,
    channel: Arc<TelegramChannel>,
    log: Arc<EventLog>,
    offsets: Arc<MemoryOffsets>,
    stop: CancelHandle,
    task: tokio::task::JoinHandle<()>,
}

impl TelegramRig {
    async fn new() -> Self {
        let bot = FakeBot::start().await;
        let http = Arc::new(HyperHttp::new(&bot.url(), &Roots::Pem(CA.to_vec()), true).unwrap());
        let api = Api::new(TOKEN, http, Arc::new(TokioClock));
        let cfg = TelegramConfig {
            owner_ids: vec![1],
            other_bot_ids: vec![888],
        };
        let offsets = Arc::new(MemoryOffsets::default());
        let channel = Arc::new(TelegramChannel::new(
            TOKEN,
            &cfg,
            api,
            Arc::new(TokioClock),
            offsets.clone(),
        ));
        let log = Arc::new(EventLog::new(vec![BotCommand {
            command: "start".into(),
            description: "Start".into(),
        }]));
        let (stop, cancel): (CancelHandle, Cancel) = cancel_pair();
        let task = {
            let (ch, log) = (channel.clone(), log.clone());
            tokio::spawn(async move {
                let _ = ch.run(log, cancel).await;
            })
        };
        Self {
            offsets,
            bot,
            channel,
            log,
            stop,
            task,
        }
    }
}

impl Drop for TelegramRig {
    fn drop(&mut self) {
        self.stop.cancel();
        self.task.abort();
    }
}

impl Rig for TelegramRig {
    fn channel(&self) -> Arc<dyn Channel> {
        self.channel.clone()
    }

    fn chunk_limit(&self) -> usize {
        CHUNK_LIMIT
    }

    fn delivered(&self, to: &ConvKey) -> Vec<Delivered> {
        let (chat, thread) = to.native();
        self.bot
            .messages(chat, thread)
            .into_iter()
            .map(|m| Delivered {
                at: MessageRef {
                    conv: *to,
                    id: MessageId::from_native(m.id),
                },
                text: m.text,
                rows: m
                    .rows
                    .into_iter()
                    .map(|r| {
                        r.into_iter()
                            .map(|(label, data)| Choice::new(data, label))
                            .collect()
                    })
                    .collect(),
                file: None,
                edited: m.edited,
                kept: None,
            })
            .collect()
    }

    fn script_failure(&self, ok_sends: usize) {
        self.bot.fail_after(ok_sends);
    }

    fn thread(&self) -> ConvKey {
        ConvKey::from_native(1, 7)
    }

    fn gone_thread(&self) -> ConvKey {
        self.bot.mark_gone(1, 8);
        ConvKey::from_native(1, 8)
    }

    async fn press(&self, on: &MessageRef, choice: &str, from_owner: bool) {
        let (chat, _) = on.conv.native();
        self.bot.push_press(
            if from_owner { 1 } else { 99 },
            chat,
            on.id.native(),
            choice,
        );
    }

    async fn say(&self, from_owner: bool, text: &str) {
        self.bot
            .push_message(if from_owner { 1 } else { 99 }, 1, text);
    }

    async fn next_event(&self) -> Option<Inbound> {
        self.log.next().await
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn telegram_channel_passes_the_conformance_suite() {
    conformance::run_all(|| async { TelegramRig::new().await }).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn connect_announces_commands_and_learns_the_name_and_reuses_one_connection() {
    let rig = TelegramRig::new().await;
    rig.say(true, "hi").await;
    assert!(rig.next_event().await.is_some());
    let calls = rig.bot.calls();
    assert_eq!(calls[0].0, "getMe");
    assert_eq!(calls[1].0, "setMyCommands");
    assert_eq!(
        calls[1].1["commands"][0],
        serde_json::json!({"command": "start", "description": "Start"})
    );
    assert_eq!(rig.channel.self_name().as_deref(), Some("test_bot"));
    assert_eq!(rig.channel.owner_conversation().native(), (1, 0));
    // keep-alive: polling, sending and the like all went over one connection
    let to = ConvKey::from_native(1, 0);
    for _ in 0..3 {
        rig.channel.send_exact(&to, "x").await.unwrap();
    }
    assert_eq!(
        rig.bot.connections(),
        2,
        "one for the long poll, one for the sends (HTTP/1.1 keep-alive)"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_offset_is_saved_before_the_event_is_handled_and_updates_are_not_repeated() {
    let rig = TelegramRig::new().await;
    rig.say(true, "one").await;
    rig.say(true, "two").await;
    let (a, b) = (rig.next_event().await, rig.next_event().await);
    assert!(matches!(a, Some(Inbound::Message(m)) if m.text == "one"));
    assert!(matches!(b, Some(Inbound::Message(m)) if m.text == "two"));
    assert!(
        rig.next_event().await.is_none(),
        "an update is handed over once"
    );
    assert_eq!(
        rig.offsets.get(),
        Some(3),
        "saved: the id of the last update plus one"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn exposure_and_reactions() {
    let rig = TelegramRig::new().await;
    let e = rig.channel.tool_exposure(&[-100, 5]);
    assert_eq!(e.ids, vec![-100, 5, 777]);
    assert_eq!(e.bots, vec![777, 888]);
    assert!(rig.channel.reaction_set().is_some());
    assert_eq!(rig.channel.id().0, "telegram");
}
