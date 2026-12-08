//! The run registry of the watchers `Control` (Python `watch/control.py:49-100`): which process is which run.
//!
//! The control socket server itself is not here (stage 2e); this is only what the claude runner feeds
//! (`on_spawn`, `on_exit`) and what the sockets ask (`caller_of`, `who`).
//!
//! # Tags
//!
//! Python's `tag` is `None` or a tuple whose first item names the kind. The Rust [`Tag`] is an enum:
//!
//! | Python | Rust | made by |
//! |---|---|---|
//! | `None` | [`Tag::None`] | groups, forwarded messages, watcher agent steps |
//! | `("chat", profile, chat_id, thread_id, words)` (5-tuple) | [`Tag::Chat`] | `bot.py:596`, the owner's private chat |
//! | `("builder", profile, name)` (3-tuple) | [`Tag::Builder`] | `engine.py:834`, the watcher builder |
//! | `("social", profile)` (2-tuple) | [`Tag::Social`] | `bot.py:594`, social mode |
//! | any other tuple | [`Tag::Other`] | nothing today; [`Registry::who`] answers `None` for it |
//!
//! One difference, unreachable today: Python's `who` takes any 3-tuple whose `origin` starts with `builder:` for a
//! builder, and any 5-tuple with origin `private` and first item `chat` for a private run (the first item is checked
//! there, not for the builder). The only tag that makes the origin `builder:...` is the builder tag itself, so the
//! cases are the same.

use std::collections::HashMap;
use std::path::Path;
use std::sync::{Mutex, PoisonError};

use pytext::strs;

/// What a run was started for (Python's `tag`). See the module docs for the mapping.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum Tag {
    /// `None`.
    #[default]
    None,
    /// `("chat", profile, chat_id, thread_id, words)`: the owner's own words in their private chat.
    Chat {
        /// The profile name.
        profile: String,
        /// The chat.
        chat_id: i64,
        /// The topic (0 for the main chat).
        thread_id: i64,
        /// The owner's words (at most 4000 characters), recorded by `watchers build`.
        words: String,
    },
    /// `("builder", profile, name)`.
    Builder {
        /// The profile name.
        profile: String,
        /// The watcher being built.
        name: String,
    },
    /// `("social", profile)`.
    Social {
        /// The profile name.
        profile: String,
    },
    /// Any other tuple.
    Other,
}

/// Python's `engine.Caller`: where a run comes from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Caller {
    /// `private`, `group:...`, `forwarded:...`, `watcher:...` or `builder:<profile>/<name>`.
    pub origin: String,
    /// What the run was started for.
    pub tag: Tag,
    /// Its topic has limits of its own (`/topic`).
    pub limited: bool,
}

/// Python's `control.Who.kind`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WhoKind {
    /// The owner's private chat.
    Private,
    /// The watcher builder.
    Builder,
    /// Social mode.
    Social,
}

impl WhoKind {
    /// The Python string.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Private => "private",
            Self::Builder => "builder",
            Self::Social => "social",
        }
    }
}

/// Python's `control.Who`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Who {
    /// Which kind of run.
    pub kind: WhoKind,
    /// The profile.
    pub profile: String,
    /// Builder: its watcher.
    pub name: Option<String>,
    /// The run.
    pub caller: Caller,
}

/// The `callers` table of `Control`.
#[derive(Debug, Default)]
pub struct Registry {
    callers: Mutex<HashMap<i64, Caller>>,
}

/// How far up the parents `caller_of` looks.
pub const MAX_HOPS: u32 = 64;

impl Registry {
    /// An empty registry.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// `Control.on_spawn`: a builder run's origin becomes `builder:<profile>/<name>`.
    pub fn on_spawn(&self, pid: i64, origin: &str, tag: Tag, limited: bool) {
        let origin = match &tag {
            Tag::Builder { profile, name } => format!("builder:{profile}/{name}"),
            _ => origin.to_owned(),
        };
        self.table().insert(
            pid,
            Caller {
                origin,
                tag,
                limited,
            },
        );
    }

    /// `Control.on_exit`.
    pub fn on_exit(&self, pid: i64) {
        self.table().remove(&pid);
    }

    /// How many runs are registered.
    #[must_use]
    pub fn len(&self) -> usize {
        self.table().len()
    }

    /// No run is registered.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.table().is_empty()
    }

    /// `Control.caller_of`: the run `pid` belongs to, looking up through its parents (at most [`MAX_HOPS`]), read
    /// from `/proc`.
    #[must_use]
    pub fn caller_of(&self, pid: i64) -> Option<Caller> {
        self.caller_of_in(Path::new("/proc"), pid)
    }

    /// [`caller_of`](Self::caller_of) with the `/proc` folder given (tests).
    #[must_use]
    pub fn caller_of_in(&self, proc_root: &Path, mut pid: i64) -> Option<Caller> {
        let mut seen = 0;
        while pid > 1 && seen < MAX_HOPS {
            if let Some(c) = self.table().get(&pid) {
                return Some(c.clone());
            }
            let stat = std::fs::read(proc_root.join(pid.to_string()).join("stat")).ok()?;
            pid = parent_of(&stat)?;
            seen += 1;
        }
        None
    }

    /// `Control.who`.
    #[must_use]
    pub fn who(caller: Option<&Caller>) -> Option<Who> {
        let caller = caller?;
        match &caller.tag {
            Tag::Chat { profile, .. } if caller.origin == "private" => Some(Who {
                kind: WhoKind::Private,
                profile: profile.clone(),
                name: None,
                caller: caller.clone(),
            }),
            Tag::Builder { profile, name } if caller.origin.starts_with("builder:") => Some(Who {
                kind: WhoKind::Builder,
                profile: profile.clone(),
                name: Some(name.clone()),
                caller: caller.clone(),
            }),
            Tag::Social { profile } if caller.origin == "forwarded:social" => Some(Who {
                kind: WhoKind::Social,
                profile: profile.clone(),
                name: None,
                caller: caller.clone(),
            }),
            _ => None,
        }
    }

    fn table(&self) -> std::sync::MutexGuard<'_, HashMap<i64, Caller>> {
        self.callers.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

/// `int(stat[stat.rindex(")") + 2:].split()[1])` on the ASCII text of `/proc/<pid>/stat` (bytes above 127 are
/// replacement characters there, which are neither whitespace nor digits): the parent's pid. `None` where Python
/// raises `ValueError` or `IndexError`.
fn parent_of(stat: &[u8]) -> Option<i64> {
    let close = stat.iter().rposition(|&b| b == b')')?;
    let rest = stat.get(close + 2..).unwrap_or(&[]);
    let word = rest
        .split(|&b| matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c | 0x1c..=0x1f))
        .filter(|w| !w.is_empty())
        .nth(1)?;
    let text = std::str::from_utf8(word).ok()?;
    // Python's int() also takes underscores and other digits; /proc never has them. `strip` is for symmetry.
    strs::strip(text).parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_parent_is_the_second_word_after_the_last_paren() {
        assert_eq!(parent_of(b"12 (bash) S 7 12 12 0"), Some(7));
        assert_eq!(parent_of(b"12 (a) b) c) S 9 1"), Some(9));
        assert_eq!(parent_of(b"12 (x) S"), None);
        assert_eq!(parent_of(b"no paren"), None);
        assert_eq!(parent_of(b"12 (x) S abc 1"), None);
        assert_eq!(parent_of(b"12 (x)"), None);
        assert_eq!(parent_of(b"12 (x) S -3"), Some(-3));
    }

    #[test]
    fn a_builder_origin_is_rewritten() {
        let r = Registry::new();
        r.on_spawn(
            5,
            "private",
            Tag::Builder {
                profile: "main".into(),
                name: "mail".into(),
            },
            false,
        );
        let c = r
            .caller_of_in(Path::new("/nonexistent"), 5)
            .unwrap_or_else(|| {
                panic!("registered");
            });
        assert_eq!(c.origin, "builder:main/mail");
        let w = Registry::who(Some(&c)).unwrap_or_else(|| panic!("who"));
        assert_eq!(w.kind, WhoKind::Builder);
        assert_eq!(w.name.as_deref(), Some("mail"));
        r.on_exit(5);
        assert!(r.is_empty());
    }
}
