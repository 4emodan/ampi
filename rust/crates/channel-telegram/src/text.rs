//! Claude's Markdown to Telegram messages: `src/assistant_bridge/text.py`, rule for rule.
//!
//! Every Python `re` pattern is compiled once through [`pytext::PyRegex`] (Python's `\w`, `\s`, `\d`, `$` and
//! lookaround semantics, S5), and the `str` helpers are `pytext::strs`. Lengths are code points, as in Python
//! (`CHUNK_LIMIT` is 3800 code points, not UTF-16 units). Nothing here uses `char::is_whitespace` or the
//! standard library's Unicode classes for Python semantics.

use std::fmt;
use std::sync::OnceLock;

use pytext::{Flags, PyMatch, PyReError, PyRegex, strs};

/// `text.TELEGRAM_LIMIT` (`text.py:8`): Telegram's own limit in UTF-16 units; not used for splitting.
pub const TELEGRAM_LIMIT: usize = 4096;
/// `text.CHUNK_LIMIT` (`text.py:9`): the chunk size in code points, "leaves room for re-opened code fences".
pub const CHUNK_LIMIT: usize = 3800;

/// A regex failure inside the text rules (the backtracking budget of `fancy-regex`). Python's `re` would run
/// on, perhaps for long; the callers fall back to plain text. Not reachable with ordinary input.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TextError(pub String);

impl fmt::Display for TextError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "text rule failed: {}", self.0)
    }
}

impl std::error::Error for TextError {}

impl From<PyReError> for TextError {
    fn from(e: PyReError) -> Self {
        Self(e.to_string())
    }
}

/// A pattern of the Python source, compiled on first use.
struct Pat {
    src: &'static str,
    flags: Flags,
    cell: OnceLock<Result<PyRegex, PyReError>>,
}

impl Pat {
    const fn new(src: &'static str, flags: Flags) -> Self {
        Self {
            src,
            flags,
            cell: OnceLock::new(),
        }
    }

    fn get(&self) -> Result<&PyRegex, TextError> {
        match self.cell.get_or_init(|| PyRegex::new(self.src, self.flags)) {
            Ok(r) => Ok(r),
            Err(e) => Err(TextError(format!("{}: {e}", self.src))),
        }
    }

    fn match_<'t>(&self, s: &'t str) -> Result<Option<PyMatch<'t>>, TextError> {
        Ok(self.get()?.match_(s)?)
    }

    fn sub_with(
        &self,
        s: &str,
        f: impl FnMut(&PyMatch<'_>) -> String,
    ) -> Result<String, TextError> {
        Ok(self.get()?.sub_with(s, 0, f)?)
    }

    fn sub(&self, s: &str, template: &str) -> Result<String, TextError> {
        Ok(self.get()?.sub(s, template, 0)?)
    }
}

// text.py:11-12
static FENCE_LINE: Pat = Pat::new(r"^\s*```([\w+#.-]*)\s*$", Flags::NONE);
static FENCE_BLOCK: Pat = Pat::new(r"```([\w+#.-]*)[ \t]*\n(.*?)```", Flags::S);
// text.py:83, 87, 90, 94 (inside `_blocks`)
static HEADING: Pat = Pat::new(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", Flags::NONE);
static RULE: Pat = Pat::new(r"^\s*([-*_])(\s*\1){2,}\s*$", Flags::NONE);
static BULLET: Pat = Pat::new(r"^(\s*)[-*+]\s+(.*)$", Flags::NONE);
static QUOTE: Pat = Pat::new(r"^\s*>\s?(.*)$", Flags::NONE);
// text.py:109, 111-112, 119, 122 (inside `_inline`)
static CODE_SPAN: Pat = Pat::new(r"`([^`\n]+)`", Flags::NONE);
static LINK: Pat = Pat::new(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)", Flags::NONE);
static BARE_URL: Pat = Pat::new(r"https?://[^\s*]+", Flags::NONE);
static MARKER: Pat = Pat::new(r"\x00(\d+)\x00", Flags::NONE);
// text.py:127-131 (inside `_emphasis`)
static BOLD_STARS: Pat = Pat::new(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", Flags::NONE);
static BOLD_UNDER: Pat = Pat::new(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", Flags::NONE);
static STRIKE: Pat = Pat::new(r"~~(?=\S)(.+?)(?<=\S)~~", Flags::NONE);
static ITALIC_STAR: Pat = Pat::new(
    r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])",
    Flags::NONE,
);
static ITALIC_UNDER: Pat = Pat::new(
    r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])",
    Flags::NONE,
);

/// `html.escape(s, quote=quote)`: `&`, `<`, `>` and, with `quote`, `"` and `'` (`&quot;`, `&#x27;`).
#[must_use]
pub fn html_escape(s: &str, quote: bool) -> String {
    let mut out = String::with_capacity(s.len() + 8);
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' if quote => out.push_str("&quot;"),
            '\'' if quote => out.push_str("&#x27;"),
            c => out.push(c),
        }
    }
    out
}

/// The marks `_blocks` writes (`text.py:88, 92, 96`): ten U+2500, a bullet U+2022, U+258E.
const HR: &str = "\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}";
const BULLET_MARK: char = '\u{2022}';
const QUOTE_MARK: char = '\u{258e}';

/// len(s): code points.
fn char_len(s: &str) -> usize {
    s.chars().count()
}

/// `text.split_markdown(text, limit)` (`text.py:15-61`): chunks under `limit` code points, preferring line
/// breaks and keeping code fences balanced. Strips first; empty text gives no chunks; empty chunks are dropped.
///
/// # Errors
/// [`TextError`] if the fence pattern cannot run (not reachable in practice).
pub fn split_markdown(text: &str, limit: usize) -> Result<Vec<String>, TextError> {
    let text = strs::strip(text);
    if text.is_empty() {
        return Ok(Vec::new());
    }
    let budget = limit.saturating_sub(40).max(100);

    // text.py:22-29: lines longer than the budget are cut at the last space in the first `budget` characters,
    // when that is past the middle, else at `budget`.
    let mut lines: Vec<String> = Vec::new();
    for raw in text.split('\n') {
        let mut line: Vec<char> = raw.chars().collect();
        while line.len() > budget {
            // `line.rfind(" ", 0, budget)`: the last space among the first `budget` characters, -1 if none
            let found = line[..budget].iter().rposition(|&c| c == ' ');
            let cut = match found {
                Some(i) if i > budget / 2 => i,
                _ => budget,
            };
            lines.push(line[..cut].iter().collect());
            // `line[cut:].lstrip(" ")`
            let rest = &line[cut..];
            let skip = rest.iter().take_while(|&&c| c == ' ').count();
            line = rest[skip..].to_vec();
        }
        lines.push(line.into_iter().collect());
    }

    // text.py:31-43: gather lines into chunks no longer than the budget
    let mut raw_chunks: Vec<String> = Vec::new();
    let mut current: Vec<&str> = Vec::new();
    let mut size = 0usize;
    for line in &lines {
        let mut extra = char_len(line) + usize::from(!current.is_empty());
        if !current.is_empty() && size + extra > budget {
            raw_chunks.push(current.join("\n"));
            current.clear();
            size = 0;
            extra = char_len(line);
        }
        current.push(line);
        size += extra;
    }
    if !current.is_empty() {
        raw_chunks.push(current.join("\n"));
    }

    // text.py:45-60: keep code fences balanced across chunks
    let mut chunks: Vec<String> = Vec::new();
    let mut open_lang: Option<String> = None;
    for mut chunk in raw_chunks {
        if let Some(lang) = &open_lang {
            chunk = format!("```{lang}\n{chunk}");
        }
        let mut state: Option<String> = None;
        for line in chunk.split('\n') {
            if let Some(m) = FENCE_LINE.match_(line)? {
                state = if state.is_none() {
                    Some(m.group(1).unwrap_or("").to_owned())
                } else {
                    None
                };
            }
        }
        if state.is_some() {
            chunk.push_str("\n```");
        }
        open_lang = state;
        let chunk = chunk.trim_matches('\n');
        if !strs::strip(chunk).is_empty() {
            chunks.push(chunk.to_owned());
        }
    }
    Ok(chunks)
}

/// `text.markdown_to_html(md, links)` (`text.py:64-77`): common Markdown to Telegram's HTML subset; unsupported
/// syntax stays as text. With `links` false `[text](url)` is left as written, so that text from outside cannot
/// hide an address behind other words.
///
/// # Errors
/// [`TextError`] if a pattern gives up (not reachable in practice).
pub fn markdown_to_html(md: &str, links: bool) -> Result<String, TextError> {
    let md = md.replace('\0', ""); // used as a marker below
    let mut out = String::new();
    let mut pos = 0usize;
    for m in FENCE_BLOCK.get()?.finditer(&md)? {
        let (start, end) = m.byte_span();
        out.push_str(&blocks(md.get(pos..start).unwrap_or(""), links)?);
        let lang = m.group(1).unwrap_or("");
        let code = m.group(2).unwrap_or("").trim_end_matches('\n');
        let cls = if lang.is_empty() {
            String::new()
        } else {
            format!(" class=\"language-{}\"", html_escape(lang, true))
        };
        out.push_str(&format!(
            "<pre><code{cls}>{}</code></pre>",
            html_escape(code, false)
        ));
        pos = end;
    }
    out.push_str(&blocks(md.get(pos..).unwrap_or(""), links)?);
    Ok(strs::strip(&out).to_owned())
}

/// `_blocks` (`text.py:80-99`).
fn blocks(text: &str, links: bool) -> Result<String, TextError> {
    let mut lines: Vec<String> = Vec::new();
    for line in text.split('\n') {
        if let Some(m) = HEADING.match_(line)? {
            lines.push(format!(
                "<b>{}</b>",
                inline(m.group(1).unwrap_or(""), links)?
            ));
            continue;
        }
        if RULE.match_(line)?.is_some() {
            lines.push(HR.to_owned());
            continue;
        }
        if let Some(m) = BULLET.match_(line)? {
            lines.push(format!(
                "{}{BULLET_MARK} {}",
                m.group(1).unwrap_or(""),
                inline(m.group(2).unwrap_or(""), links)?
            ));
            continue;
        }
        if let Some(m) = QUOTE.match_(line)? {
            lines.push(format!(
                "{QUOTE_MARK}{}",
                inline(m.group(1).unwrap_or(""), links)?
            ));
            continue;
        }
        lines.push(inline(line, links)?);
    }
    Ok(lines.join("\n"))
}

/// `_inline` (`text.py:102-123`): code spans and links are stashed behind `\x00N\x00` markers while the rest is
/// escaped and emphasised, then put back (repeatedly, as a link's text may itself hold a marker).
fn inline(s: &str, links: bool) -> Result<String, TextError> {
    use std::cell::RefCell;
    let stash: RefCell<Vec<String>> = RefCell::new(Vec::new());
    let keep = |fragment: String| -> String {
        let mut st = stash.borrow_mut();
        st.push(fragment);
        format!("\0{}\0", st.len() - 1)
    };

    let mut s = CODE_SPAN.sub_with(s, |m| {
        keep(format!(
            "<code>{}</code>",
            html_escape(m.group(1).unwrap_or(""), false)
        ))
    })?;
    if links {
        // an `?` inside the closure is not possible: a failing `_emphasis` is reported after the loop
        let failed: RefCell<Option<TextError>> = RefCell::new(None);
        s = LINK.sub_with(&s, |m| {
            let text = html_escape(m.group(1).unwrap_or(""), false);
            match emphasis(&text) {
                Ok(t) => keep(format!(
                    "<a href=\"{}\">{}</a>",
                    html_escape(m.group(2).unwrap_or(""), true),
                    t
                )),
                Err(e) => {
                    *failed.borrow_mut() = Some(e);
                    String::new()
                }
            }
        })?;
        if let Some(e) = failed.into_inner() {
            return Err(e);
        }
    } else {
        // addresses stay exactly as written (no emphasis inside them)
        s = BARE_URL.sub_with(&s, |m| keep(html_escape(m.as_str(), false)))?;
    }
    let mut s = emphasis(&html_escape(&s, false))?;
    let stash = stash.into_inner();
    while s.contains('\0') {
        s = MARKER.sub_with(&s, |m| {
            let idx = m.group(1).and_then(|d| d.parse::<usize>().ok());
            idx.and_then(|i| stash.get(i)).cloned().unwrap_or_default()
        })?;
    }
    Ok(s)
}

/// `_emphasis` (`text.py:126-132`): five substitutions, in this order.
fn emphasis(s: &str) -> Result<String, TextError> {
    let s = BOLD_STARS.sub(s, r"<b>\1</b>")?;
    let s = BOLD_UNDER.sub(&s, r"<b>\1</b>")?;
    let s = STRIKE.sub(&s, r"<s>\1</s>")?;
    let s = ITALIC_STAR.sub(&s, r"<i>\1</i>")?;
    ITALIC_UNDER.sub(&s, r"<i>\1</i>")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escape() {
        assert_eq!(html_escape("a&b<c>\"d'", false), "a&amp;b&lt;c&gt;\"d'");
        assert_eq!(
            html_escape("a&b<c>\"d'", true),
            "a&amp;b&lt;c&gt;&quot;d&#x27;"
        );
    }

    #[test]
    fn simple_conversions() {
        let h = |s: &str| markdown_to_html(s, true).unwrap_or_default();
        assert_eq!(h("**b** and *i*"), "<b>b</b> and <i>i</i>");
        assert_eq!(h("# Title"), "<b>Title</b>");
        assert_eq!(h("- item"), "\u{2022} item");
        assert_eq!(h("> q"), "\u{258e}q");
        assert_eq!(
            h("---"),
            "\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}\u{2500}"
        );
        assert_eq!(h("`a<b`"), "<code>a&lt;b</code>");
        assert_eq!(
            h("[t](https://e.com/a?b=1&c=2)"),
            "<a href=\"https://e.com/a?b=1&amp;c=2\">t</a>"
        );
        assert_eq!(
            markdown_to_html("[t](https://e.com)", false).unwrap_or_default(),
            "[t](https://e.com)"
        );
        assert_eq!(
            h("```rust\nlet x = 1 < 2;\n```"),
            "<pre><code class=\"language-rust\">let x = 1 &lt; 2;</code></pre>"
        );
    }

    #[test]
    fn split_basics() {
        assert_eq!(
            split_markdown("  hi  ", 3800).unwrap_or_default(),
            vec!["hi"]
        );
        assert!(split_markdown("   ", 3800).unwrap_or_default().is_empty());
        let long = "word ".repeat(2000);
        let chunks = split_markdown(&long, 3800).unwrap_or_default();
        assert!(chunks.len() >= 3 && chunks.iter().all(|c| c.chars().count() <= 3760));
    }
}
