//! The approval card as Telegram HTML: `approvals.card_text` and `approvals.shown_len` (`approvals.py:86-110`).
//! (The non-ASCII marks are written as escapes so that no tool can mangle them: U+1F510 lock, U+00B7 middle dot,
//! U+2022 bullet, U+201C/U+201D quotes, U+2705 check mark, U+1F7E2/U+1F7E1/U+1F534 the risk circles.)

use channel::{Card, RiskLevel, utf16_len};

use crate::text::html_escape;

/// `MAX_MESSAGE` of `approvals.py:29`: the card goes out styled only if it shows at most this many UTF-16 units.
pub const MAX_MESSAGE: usize = 4000;

const LOCK: char = '\u{1F510}';

fn icon(level: RiskLevel) -> char {
    match level {
        RiskLevel::Low => '\u{1F7E2}',
        RiskLevel::Medium => '\u{1F7E1}',
        RiskLevel::High => '\u{1F534}',
    }
}

fn word(level: RiskLevel) -> &'static str {
    match level {
        RiskLevel::Low => "low",
        RiskLevel::Medium => "medium",
        RiskLevel::High => "high",
    }
}

/// `card_text(item, card, styled=True)`: our own labels in bold, the details in a quote block, the reason last.
/// Nothing is cut.
#[must_use]
pub fn card_html(c: &Card) -> String {
    let esc = |s: &str| html_escape(s, false);
    let mut lines: Vec<String> = vec![
        format!("{LOCK} <b>Approval needed</b> \u{b7} #{}", c.id),
        String::new(),
        format!("<b>Who:</b> {}", esc(&c.who)),
        format!("<b>Wants:</b> {}", esc(&c.what)),
        format!("<blockquote>{}</blockquote>", esc(&c.details)),
        format!("<b>Risk:</b> {} {}", icon(c.level), word(c.level)),
    ];
    lines.extend(c.risks.iter().map(|r| format!("\u{2022} {}", esc(r))));
    if let Some(reason) = c.reason.as_deref().filter(|r| !r.is_empty()) {
        lines.push(String::new());
        lines.push(format!("<b>Reason given by the AI:</b> {}", esc(reason)));
    }
    if let Some(label) = c.grant_label.as_deref().filter(|r| !r.is_empty()) {
        lines.push(String::new());
        lines.push(format!(
            "<b>\u{201c}\u{2705} + always here\u{201d} also allows:</b> {}",
            esc(label)
        ));
    }
    lines.join("\n")
}

/// `html.unescape` of text that `html.escape(quote=False)` produced: `&amp;`, `&lt;`, `&gt;` and nothing else can
/// occur there (every other `&` was escaped to `&amp;`), so these three are all it has to know. One pass, so
/// `&amp;lt;` is `&lt;`, not `<`.
fn unescape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find('&') {
        out.push_str(&rest[..i]);
        let tail = &rest[i..];
        if let Some(t) = tail.strip_prefix("&amp;") {
            out.push('&');
            rest = t;
        } else if let Some(t) = tail.strip_prefix("&lt;") {
            out.push('<');
            rest = t;
        } else if let Some(t) = tail.strip_prefix("&gt;") {
            out.push('>');
            rest = t;
        } else {
            out.push('&');
            rest = &tail[1..];
        }
    }
    out.push_str(rest);
    out
}

/// Removes the tags `_TAG = </?(?:b|blockquote)>` (`approvals.py:106`).
fn strip_tags(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find('<') {
        out.push_str(&rest[..i]);
        let tail = &rest[i..];
        let skip = ["</blockquote>", "<blockquote>", "</b>", "<b>"]
            .iter()
            .find(|t| tail.starts_with(**t))
            .map(|t| t.len());
        match skip {
            Some(n) => rest = &tail[n..],
            None => {
                out.push('<');
                rest = &tail[1..];
            }
        }
    }
    out.push_str(rest);
    out
}

/// `shown_len(styled)` (`approvals.py:109`): the length in UTF-16 units of what the styled text shows.
#[must_use]
pub fn shown_len(styled: &str) -> usize {
    utf16_len(&unescape(&strip_tags(styled)))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn card() -> Card {
        Card {
            id: "7".into(),
            who: "Ampi <bot>".into(),
            what: "send & forget".into(),
            details: "line1\nline2".into(),
            level: RiskLevel::High,
            risks: vec!["a < b".into(), "c".into()],
            reason: Some("because".into()),
            grant_label: Some("sends to X".into()),
        }
    }

    #[test]
    fn html_of_a_card() {
        let want = "\u{1F510} <b>Approval needed</b> \u{b7} #7\n\n<b>Who:</b> Ampi &lt;bot&gt;\n<b>Wants:</b> send &amp; forget\n\
                    <blockquote>line1\nline2</blockquote>\n<b>Risk:</b> \u{1F534} high\n\u{2022} a &lt; b\n\u{2022} c\n\n\
                    <b>Reason given by the AI:</b> because\n\n<b>\u{201c}\u{2705} + always here\u{201d} also allows:</b> sends to X";
        assert_eq!(card_html(&card()), want);
        let mut c = card();
        c.reason = None;
        c.grant_label = Some(String::new());
        assert!(!card_html(&c).contains("Reason") && !card_html(&c).contains("always"));
    }

    #[test]
    fn shown_length_counts_what_is_shown_in_utf16_units() {
        assert_eq!(shown_len("<b>a</b>&amp;&lt;"), 3);
        assert_eq!(shown_len("&amp;lt;"), 4, "decoded once: &lt;");
        assert_eq!(shown_len("\u{1F510} x"), 4);
        assert_eq!(shown_len("a < b"), 5, "a lone < is text");
        let c = card();
        assert_eq!(
            shown_len(&card_html(&c)),
            utf16_len(&unescape(&strip_tags(&card_html(&c))))
        );
    }
}
