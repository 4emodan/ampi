//! `/persona` (`persona.py`), the reading half: the tone the owner set, added to the system prompt of every run whose
//! reply the owner reads. Setting it is the command's job (not ported yet).

use std::sync::OnceLock;

use pytext::pyre::{Flags, PyRegex};
use pytext::strs;

/// `KEY`: the setting.
pub const KEY: &str = "persona";

/// `MAX`: the most characters a persona may have.
pub const MAX: usize = 1500;

/// `OFF`: the words that end it.
pub const OFF: [&str; 6] = ["off", "default", "reset", "none", "выкл", "сброс"];

/// `clean`: the owner's own words, without control and direction-changing characters (newlines stay).
#[must_use]
pub fn clean(text: &str) -> String {
    use pytext::chars::{Category, category};
    let text = text
        .replace("\r\n", "\n")
        .replace('\r', "\n")
        .replace(['\u{2028}', '\u{2029}'], "\n")
        .replace('\t', " ");
    // (U+200D joins emoji.)
    let kept: String = text
        .chars()
        .filter(|&c| {
            c == '\n'
                || c == '\u{200d}'
                || !matches!(
                    category(u32::from(c)),
                    Category::Cc | Category::Cf | Category::Cs | Category::Co | Category::Cn
                )
        })
        .collect();
    let kept = kept.trim_matches('\u{200d}');
    let lines: Vec<&str> = kept.split('\n').map(strs::rstrip).collect();
    strs::strip(&lines.join("\n")).to_owned()
}

/// `describe`: the answer to a bare `/persona`.
#[must_use]
pub fn describe(text: Option<&str>) -> String {
    let mut lines = vec![format!("Persona: {}", label(text))];
    if let Some(t) = text.filter(|t| !t.is_empty()) {
        lines.push(format!("“{t}”"));
    }
    lines.push(String::new());
    lines.push("Ready-made ones:".to_owned());
    lines.extend(PRESETS.iter().map(|(n, t)| format!("/persona {n} – {t}")));
    lines.push(String::new());
    lines.push("Or in your own words: /persona Talk like a calm ship's captain, in Russian, at most five sentences.".to_owned());
    lines.push("/persona off – back to the default. It applies to all my replies here, in topics and in groups, from the next message on.".to_owned());
    lines.join("\n")
}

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
