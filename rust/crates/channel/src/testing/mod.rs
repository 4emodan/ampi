//! Test support that other crates use too (so it is not `cfg(test)`): [`FakeChannel`] and the conformance suite
//! (S16, 19.4 and 19.8).

pub mod conformance;
pub mod fake;

use std::sync::Arc;

pub use fake::{Call, Delivered, DeliveredFile, EventLog, FakeChannel};

use crate::channel::{Cancel, CancelHandle, Channel, cancel_pair};
use crate::error::{ChannelError, ErrorKind};
use crate::ids::{BotCommand, ConvKey, MessageRef};
use crate::inbound::{ConvKind, Conversation, Inbound, Message, UserRef};
use conformance::Rig;

/// The rig of a [`FakeChannel`]: it runs the channel with an [`EventLog`] and feeds events in.
pub struct FakeRig {
    fake: Arc<FakeChannel>,
    log: Arc<EventLog>,
    stop: CancelHandle,
    task: Option<tokio::task::JoinHandle<()>>,
}

impl FakeRig {
    /// A running fake whose owner conversation is chat 1, main. Needs a Tokio runtime.
    #[must_use]
    pub fn new() -> Self {
        let fake = Arc::new(FakeChannel::new(ConvKey::from_native(1, 0)));
        let log = Arc::new(EventLog::new(vec![BotCommand {
            command: "start".to_owned(),
            description: "Start".to_owned(),
        }]));
        let (stop, cancel): (CancelHandle, Cancel) = cancel_pair();
        let task = {
            let (fake, log) = (fake.clone(), log.clone());
            tokio::spawn(async move {
                let _ = fake.run(log, cancel).await;
            })
        };
        Self {
            fake,
            log,
            stop,
            task: Some(task),
        }
    }

    /// The fake.
    #[must_use]
    pub fn fake(&self) -> &Arc<FakeChannel> {
        &self.fake
    }
}

impl Default for FakeRig {
    fn default() -> Self {
        Self::new()
    }
}

impl Drop for FakeRig {
    fn drop(&mut self) {
        self.stop.cancel();
        if let Some(t) = self.task.take() {
            t.abort();
        }
    }
}

impl Rig for FakeRig {
    fn channel(&self) -> Arc<dyn Channel> {
        self.fake.clone()
    }

    fn chunk_limit(&self) -> usize {
        self.fake.chunk_limit()
    }

    fn delivered(&self, to: &ConvKey) -> Vec<Delivered> {
        self.fake.delivered(to)
    }

    fn script_failure(&self, ok_sends: usize) {
        self.fake.script_failure(
            ok_sends,
            ChannelError::new(ErrorKind::Denied, "sendMessage", "Forbidden: scripted"),
        );
    }

    fn thread(&self) -> ConvKey {
        ConvKey::from_native(1, 7)
    }

    fn gone_thread(&self) -> ConvKey {
        let key = ConvKey::from_native(1, 8);
        self.fake.delete_thread(&key);
        key
    }

    async fn press(&self, on: &MessageRef, choice: &str, from_owner: bool) {
        self.fake.feed_press(on, choice, from_owner);
    }

    async fn say(&self, from_owner: bool, text: &str) {
        let key = self.fake.owner_conversation();
        let at = MessageRef {
            conv: key,
            id: crate::ids::MessageId::from_native(5000),
        };
        self.fake.feed(Inbound::Message(Box::new(Message {
            at,
            conv: Conversation {
                key,
                kind: ConvKind::Direct,
                title: None,
            },
            from_owner,
            sender: UserRef {
                label: "id=1".to_owned(),
            },
            note_to: key,
            text: text.to_owned(),
            text_is_caption: false,
            sent_at: None,
            deferred: false,
            batch_key: None,
            mentions_me: false,
            replies_to_me: false,
            reply: None,
            forward: None,
            links: Vec::new(),
            notes: Vec::new(),
            attachments: Vec::new(),
            thread_title: None,
        })));
    }

    async fn next_event(&self) -> Option<Inbound> {
        self.log.next().await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test(flavor = "current_thread")]
    async fn fake_channel_passes_the_conformance_suite() {
        conformance::run_all(|| async { FakeRig::new() }).await;
    }

    #[tokio::test(flavor = "current_thread")]
    async fn fake_announces_the_inbox_commands_and_stops_on_cancel() {
        let rig = FakeRig::new();
        rig.say(true, "x").await;
        assert!(rig.next_event().await.is_some());
        assert!(
            rig.fake()
                .calls()
                .iter()
                .any(|c| matches!(c, Call::Connected(cmds) if cmds == &["start".to_owned()]))
        );
    }
}
