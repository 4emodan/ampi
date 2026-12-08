//! Skills (`abilities.py`): a conversation that goes on for days keeps the instructions it loaded at first and what it
//! said it can't do. When the skills changed since it last heard of them, it is told.

use std::collections::BTreeMap;
use std::path::Path;

use pyjson::{Dict, PyStr, Value};
use sha2::{Digest, Sha256};

/// `PROMPT`.
pub const PROMPT: &str = "Your abilities are the skills in .claude/skills, and they change: before you say that you can't do something, read the skill it belongs to. What earlier messages or logs say you can't do may be out of date.";

/// Skill name to what its instructions are now (a 16-hex-digit hash).
pub type Skills = BTreeMap<String, String>;

/// `NAME_RE.fullmatch`: `[a-z0-9][a-z0-9_-]{0,63}`.
fn name_ok(n: &str) -> bool {
    let b = n.as_bytes();
    !b.is_empty()
        && b.len() <= 64
        && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_' || *c == b'-')
}

/// `current`: the skills in `<workspace>/.claude/skills`.
#[must_use]
pub fn current(workspace: &Path) -> Skills {
    let mut out = Skills::new();
    let dir = workspace.join(".claude").join("skills");
    let Ok(entries) = std::fs::read_dir(&dir) else {
        return out;
    };
    let mut names: Vec<String> = entries
        .filter_map(Result::ok)
        .filter_map(|e| e.file_name().into_string().ok())
        .collect();
    names.sort();
    for name in names {
        if !name_ok(&name) {
            continue;
        }
        if let Ok(bytes) = std::fs::read(dir.join(&name).join("SKILL.md")) {
            let digest = Sha256::digest(&bytes);
            let hex: String = digest.iter().map(|b| format!("{b:02x}")).collect();
            out.insert(name, hex[..16].to_owned());
        }
    }
    out
}

/// The skills as the store holds them (a JSON object); a value that is not text can never equal a hash.
#[must_use]
pub fn from_dict(d: &Dict) -> Skills {
    d.iter()
        .map(|(k, v)| {
            let value = match v {
                Value::Str(s) => s.to_string_lossy().into_owned(),
                _ => "\u{0}not a hash".to_owned(),
            };
            (k.to_string_lossy().into_owned(), value)
        })
        .collect()
}

/// The skills as a JSON object for the store.
#[must_use]
pub fn to_dict(s: &Skills) -> Dict {
    let mut d = Dict::new();
    for (k, v) in s {
        d.insert(PyStr::from(k.as_str()), Value::str(v));
    }
    d
}

/// `note`: for a conversation that goes on. `told` is what it was last told of (`None`: from before this was kept).
#[must_use]
pub fn note(told: Option<&Skills>, now: &Skills) -> String {
    if told == Some(now) || (told.is_none_or(BTreeMap::is_empty) && now.is_empty()) {
        return String::new();
    }
    let what = match told {
        None => "Your skills may have changed since this conversation began".to_owned(),
        Some(told) => {
            let changed: Vec<&str> = now
                .iter()
                .filter(|(n, h)| told.get(*n).is_some_and(|t| t != *h))
                .map(|(n, _)| n.as_str())
                .collect();
            let new: Vec<&str> = now
                .keys()
                .filter(|n| !told.contains_key(*n))
                .map(String::as_str)
                .collect();
            let removed: Vec<&str> = told
                .keys()
                .filter(|n| !now.contains_key(*n))
                .map(String::as_str)
                .collect();
            let parts: Vec<String> = [("changed", changed), ("new", new), ("removed", removed)]
                .into_iter()
                .filter(|(_, v)| !v.is_empty())
                .map(|(w, v)| format!("{w}: {}", v.join(", ")))
                .collect();
            format!(
                "Your skills changed since your last turn here: {}",
                parts.join("; ")
            )
        }
    };
    format!(
        "[From the bridge, not the owner: {what}. Skill text already in this conversation, and anything you said here you can't do, may be out of date. Before using one of them or saying something can't be done, read its file again (Read .claude/skills/NAME/SKILL.md).]"
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(pairs: &[(&str, &str)]) -> Skills {
        pairs
            .iter()
            .map(|(a, b)| ((*a).to_owned(), (*b).to_owned()))
            .collect()
    }

    #[test]
    fn names() {
        assert!(
            name_ok("a") && name_ok("tg-read_2") && !name_ok("A") && !name_ok("-a") && !name_ok("")
        );
        assert!(name_ok(&"a".repeat(64)) && !name_ok(&"a".repeat(65)));
    }

    #[test]
    fn notes() {
        assert_eq!(note(None, &Skills::new()), "");
        assert_eq!(note(Some(&Skills::new()), &Skills::new()), "");
        assert_eq!(note(Some(&s(&[("a", "1")])), &s(&[("a", "1")])), "");
        assert!(
            note(None, &s(&[("a", "1")]))
                .contains("may have changed since this conversation began")
        );
        let n = note(
            Some(&s(&[("a", "1"), ("b", "2")])),
            &s(&[("a", "9"), ("c", "3")]),
        );
        assert!(n.contains("changed: a; new: c; removed: b."), "{n}");
    }
}
