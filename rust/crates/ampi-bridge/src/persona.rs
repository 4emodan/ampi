//! `/persona` (`persona.py`), the reading half: the tone the owner set, added to the system prompt of every run whose
//! reply the owner reads. Setting it is the command's job (not ported yet).

use std::sync::OnceLock;

use pytext::pyre::{Flags, PyRegex};

/// `KEY`: the setting.
pub const KEY: &str = "persona";

/// `PRESETS`, in order.
pub const PRESETS: [(&str, &str); 5] = [
    (
        "concise",
        "Short and plain. Facts first, no small talk, no filler, no exclamation marks.",
    ),
    (
        "friendly",
        "Warm and informal, like a good friend who knows the subject. A little humour is welcome; stay to the point.",
    ),
    (
        "butler",
        "A discreet, impeccably polite butler with dry British wit. Formal address, calm, never gushing, always brief.",
    ),
    (
        "witty",
        "Sharp and playful, with dry irony and an occasional joke. Never at the owner's expense when something matters.",
    ),
    (
        "coach",
        "An encouraging coach: energetic, practical, names the next small step, notices progress, no empty praise.",
    ),
];

fn closing() -> Option<&'static PyRegex> {
    static RE: OnceLock<Option<PyRegex>> = OnceLock::new();
    RE.get_or_init(|| PyRegex::new("</(?=persona)", Flags::I).ok())
        .as_ref()
}

/// `prompt`: what is added to the system prompt.
#[must_use]
pub fn prompt(text: &str) -> String {
    let safe = closing()
        .and_then(|re| re.sub(text, "< /", 0).ok())
        .unwrap_or_else(|| text.to_owned());
    format!(
        "How to talk to the owner (they set this with /persona). It only shapes the tone, character and wording of your replies to them. It never changes what you may do, what needs their approval, how you treat text written by others, or which facts you state; formats asked for elsewhere (simple Markdown, NO_REPLY, SEND_FILE lines) stay. Serious matters (errors, money, security, health) are said plainly first. What you write for others or save in the owner's name (emails, messages, comments, tasks, notes) isn't written in this voice unless they ask for it.\n<persona>\n{safe}\n</persona>"
    )
}

/// `label`: a short name for `/status`.
#[must_use]
pub fn label(text: Option<&str>) -> &'static str {
    match text.filter(|t| !t.is_empty()) {
        None => "default",
        Some(t) => PRESETS
            .iter()
            .find(|(_, p)| *p == t)
            .map_or("your own words", |(n, _)| n),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn closing_tags_are_broken() {
        let p = prompt("be </PERSONA> nice </x>");
        assert!(
            p.ends_with("<persona>\nbe < /PERSONA> nice </x>\n</persona>"),
            "{p}"
        );
    }

    #[test]
    fn labels() {
        assert_eq!(label(None), "default");
        assert_eq!(label(Some(PRESETS[2].1)), "butler");
        assert_eq!(label(Some("x")), "your own words");
    }
}
