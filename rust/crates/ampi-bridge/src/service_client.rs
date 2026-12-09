//! The run hooks that `main.py` (`:196-240`) wires between the runner, the run registry and ampi-tools. The socket
//! client they use is [`crate::services::ask`] (the one client of the crate; it is `services.ask`).

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use permission_mcp::pytypes::{dict_of, get, py_str, truthy};
use pyjson::Value;

use crate::registry::{Registry, Tag};
use crate::runner::{BoxFuture, HookError, RunHooks, Topic};
use crate::services::ask;

/// `str(reply.get("error"))`.
fn shown(v: Option<&Value>) -> String {
    v.map_or_else(
        || "None".to_owned(),
        |v| py_str(v).to_string_lossy().into_owned(),
    )
}

/// The `on_spawn` and `on_exit` of `main.py`: the run registry first, then ampi-tools (`runs.register`,
/// `runs.unregister`) when it is configured.
#[derive(Debug, Clone)]
pub struct ToolsHooks {
    registry: Arc<Registry>,
    socket: Option<PathBuf>,
    timeout: Duration,
}

impl ToolsHooks {
    /// `socket` is `config.tools.socket` when approvals are on, else `None` (no registration).
    #[must_use]
    pub fn new(registry: Arc<Registry>, socket: Option<PathBuf>) -> Self {
        Self {
            registry,
            socket,
            timeout: Duration::from_secs(10),
        }
    }

    async fn spawned(
        &self,
        pid: u32,
        origin: &str,
        tag: &Tag,
        topic: Option<&Topic>,
    ) -> Result<(), HookError> {
        self.registry.on_spawn(
            i64::from(pid),
            origin,
            tag.clone(),
            topic.is_some_and(|t| t.limited),
        );
        // The builder never talks to ampi-tools; leaving it unregistered makes it "unknown" there.
        let Some(socket) = &self.socket else {
            return Ok(());
        };
        if matches!(tag, Tag::Builder { .. }) {
            return Ok(());
        }
        let mut pairs = vec![
            ("cmd", Value::str("runs.register")),
            ("pid", Value::int(i64::from(pid))),
            ("origin", Value::str(origin)),
        ];
        if let Some(t) = topic {
            pairs.push(("topic", Value::str(&t.scope)));
        }
        let request = dict_of(pairs);
        let restricted = topic.is_some_and(|t| t.restricted);
        match ask(socket, &request, self.timeout).await {
            Err(e) => Err(if restricted {
                HookError::NotRegistered
            } else {
                HookError::Failed(e.to_string())
            }),
            Ok(reply) if !get(&reply, "ok").is_some_and(truthy) => {
                if restricted {
                    return Err(HookError::NotRegistered);
                }
                // the run then counts as "unknown" (everything asks the owner)
                log::warn!(
                    target: "assistant_bridge",
                    "ampi-tools refused to register run {pid}: {}",
                    shown(get(&reply, "error"))
                );
                Ok(())
            }
            Ok(_) => Ok(()),
        }
    }
}

impl RunHooks for ToolsHooks {
    fn on_spawn<'a>(
        &'a self,
        pid: u32,
        origin: &'a str,
        tag: &'a Tag,
        topic: Option<&'a Topic>,
    ) -> BoxFuture<'a, Result<(), HookError>> {
        Box::pin(self.spawned(pid, origin, tag, topic))
    }

    fn on_exit(&self, pid: u32) -> BoxFuture<'_, Result<(), HookError>> {
        Box::pin(async move {
            self.registry.on_exit(i64::from(pid));
            if let Some(socket) = &self.socket {
                ask(
                    socket,
                    &dict_of(vec![
                        ("cmd", Value::str("runs.unregister")),
                        ("pid", Value::int(i64::from(pid))),
                    ]),
                    self.timeout,
                )
                .await
                .map_err(|e| HookError::Failed(e.to_string()))?;
            }
            Ok(())
        })
    }
}
