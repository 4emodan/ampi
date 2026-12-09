//! `OwnerPort` (S16, 19.4): "message the owner" over the profile's primary channel. Built in `main`; the engine,
//! approvals and permissions use [`OwnerPort::owner`] and the three call shapes of the [`Channel`]; the restart
//! message goes to each pending conversation directly, not through here.

use std::sync::Arc;

use crate::channel::Channel;
use crate::content::Content;
use crate::ids::ConvKey;

/// The owner's end of a channel.
#[derive(Clone)]
pub struct OwnerPort {
    channel: Arc<dyn Channel>,
}

impl OwnerPort {
    /// The owner's port over `channel`.
    #[must_use]
    pub fn new(channel: Arc<dyn Channel>) -> Self {
        Self { channel }
    }

    /// The channel behind it.
    #[must_use]
    pub fn channel(&self) -> &Arc<dyn Channel> {
        &self.channel
    }

    /// The owner's own conversation (`owner_chat_id`, main).
    #[must_use]
    pub fn owner(&self) -> ConvKey {
        self.channel.owner_conversation()
    }

    /// `ProfileBot.notify` (`bot.py:697-702`): a short plain message to the owner's own conversation, chunked as
    /// `_send_text` does. A failure is a warning, never an error.
    pub async fn notify(&self, text: &str) {
        let to = self.owner();
        if let Err(e) = self
            .channel
            .send_chunked(&to, Content::Plain(text.to_owned()))
            .await
        {
            log::warn!("could not notify the owner: {e}");
        }
    }
}
