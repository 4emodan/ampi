//! The mirrored constants of `ampi_tools/permissions.py`: `OUTSIDE_TOOLS`, `MAX_ROLE`, and the two scope names.

/// `permissions.OUTSIDE_TOOLS`: the tools an agent step may be given to reach outside, by group.
pub const OUTSIDE_TOOLS: [(&str, &[&str]); 3] = [
    ("tg-read", &["Bash(tg-read:*)"]),
    ("web", &["WebSearch", "WebFetch"]),
    ("browse", &["Bash(browse:*)"]),
];

/// `permissions.MAX_ROLE`: the highest role number.
pub const MAX_ROLE: i64 = 1000;

/// `permissions.watcher_scope(profile, name)`.
#[must_use]
pub fn watcher_scope(profile: &str, name: &str) -> String {
    format!("watcher:{profile}/{name}")
}

/// `permissions.topic_scope(profile, place, thread)`.
#[must_use]
pub fn topic_scope(profile: &str, place: &str, thread: i64) -> String {
    format!("topic:{profile}/{place}/{thread}")
}
