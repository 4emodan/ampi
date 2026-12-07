//! `mimetypes.guess_type` of Python 3.12.3, which httpx asks for the `Content-Type` of a file part
//! (`_guess_content_type`, httpx 0.28.1: `mimetypes.guess_type(filename)[0] or "application/octet-stream"`).
//!
//! Python's answer depends on the host: it starts from its built-in table ([`super::mime_defaults`], generated from
//! 3.12.3) and then reads [`KNOWN_FILES`] in order, each one that exists replacing what came before
//! (`mimetypes.init`). This does the same at run time, so **the server's `/etc/mime.types` decides**, as it does for
//! the Python bridge: `.md` is `text/markdown` where that file says so and unknown where it does not.
//!
//! The name goes through `urllib.parse.urlparse` first in 3.12.3 (a name such as `a:b.txt` or `x?.txt` is not a
//! plain path to it); that is reproduced below, up to the `ValueError`s Python raises for a malformed bracketed host
//! (such a name has no answer here: the file goes out as `application/octet-stream`).

use std::collections::HashMap;
use std::path::Path;
use std::sync::OnceLock;

use super::mime_defaults::{ENCODINGS, SUFFIXES, TYPES};

/// `mimetypes.knownfiles` (3.12.3 on POSIX), in the order `init` reads them.
pub const KNOWN_FILES: [&str; 9] = [
    "/etc/mime.types",
    "/etc/httpd/mime.types",
    "/etc/httpd/conf/mime.types",
    "/etc/apache/mime.types",
    "/etc/apache2/mime.types",
    "/usr/local/etc/httpd/conf/mime.types",
    "/usr/local/lib/netscape/mime.types",
    "/usr/local/etc/httpd/conf/mime.types",
    "/usr/local/etc/mime.types",
];

/// A `MimeTypes()` database (the strict table: `guess_type(name)` has `strict=True`).
#[derive(Clone, Debug)]
pub struct MimeDb {
    types: HashMap<String, String>,
    suffixes: HashMap<String, String>,
    encodings: HashMap<String, String>,
}

/// `str.split()`: Unicode whitespace, which for Python also includes U+001C to U+001F.
fn is_py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `posixpath.splitext`.
fn splitext(p: &str) -> (&str, &str) {
    let sep = p.rfind('/').map_or(0, |i| i + 1);
    let Some(dot) = p.rfind('.') else {
        return (p, "");
    };
    if dot < sep {
        return (p, "");
    }
    // a name that is only dots before the last one has no extension (`.bashrc`, `...`)
    if p[sep..dot].chars().all(|c| c == '.') {
        return (p, "");
    }
    (&p[..dot], &p[dot..])
}

const SCHEME_CHARS: &str = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-.";
const USES_PARAMS: [&str; 15] = [
    "", "ftp", "hdl", "prospero", "http", "imap", "https", "shttp", "rtsp", "rtspu", "sip", "sips",
    "mms", "sftp", "tel",
];

/// `urllib.parse.urlparse(url)` as far as `guess_type` looks: `(scheme, path)`, or `None` where Python raises.
fn urlparse(url: &str) -> Option<(String, String)> {
    let mut url: String = url
        .trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = String::new();
    if let Some(i) = url.find(':')
        && i > 0
        && url.chars().next().is_some_and(|c| c.is_ascii_alphabetic())
        && url[..i].chars().all(|c| SCHEME_CHARS.contains(c))
    {
        scheme = url[..i].to_ascii_lowercase();
        url = url[i + 1..].to_owned();
    }
    if url.starts_with("//") {
        let rest = &url[2..];
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        let netloc = &rest[..end];
        if netloc.contains('[') != netloc.contains(']') {
            return None;
        }
        url = rest[end..].to_owned();
    }
    if let Some(i) = url.find('#') {
        url.truncate(i);
    }
    if let Some(i) = url.find('?') {
        url.truncate(i);
    }
    if USES_PARAMS.contains(&scheme.as_str()) && url.contains(';') {
        let from = url.rfind('/').unwrap_or(0);
        if let Some(i) = url[from..].find(';') {
            url.truncate(from + i);
        }
    }
    Some((scheme, url))
}

impl MimeDb {
    /// Python's built-in tables, before any file is read.
    #[must_use]
    pub fn defaults() -> Self {
        let pairs = |t: &[(&str, &str)]| -> HashMap<String, String> {
            t.iter()
                .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
                .collect()
        };
        Self {
            types: pairs(TYPES),
            suffixes: pairs(SUFFIXES),
            encodings: pairs(ENCODINGS),
        }
    }

    /// `MimeTypes.readfp`: lines of `type ext ext ...`, a word starting with `#` ends the line.
    pub fn read_text(&mut self, text: &str) {
        // universal newlines, as Python's text mode reads them
        for line in text.replace("\r\n", "\n").replace('\r', "\n").lines() {
            let mut words: Vec<&str> = line.split(is_py_space).filter(|w| !w.is_empty()).collect();
            if let Some(i) = words.iter().position(|w| w.starts_with('#')) {
                words.truncate(i);
            }
            let Some((kind, exts)) = words.split_first() else {
                continue;
            };
            for ext in exts {
                self.types.insert(format!(".{ext}"), (*kind).to_owned());
            }
        }
    }

    /// `mimetypes.init` over `files`: those that are files are read, in order; one that cannot be read is skipped
    /// (Python would raise).
    #[must_use]
    pub fn from_files(files: &[&str]) -> Self {
        let mut db = Self::defaults();
        for f in files {
            if Path::new(f).is_file()
                && let Ok(bytes) = std::fs::read(f)
            {
                db.read_text(&String::from_utf8_lossy(&bytes));
            }
        }
        db
    }

    /// `MimeTypes.guess_type(name)[0]` (strict).
    #[must_use]
    pub fn guess_type(&self, name: &str) -> Option<String> {
        let (scheme, url) = match urlparse(name) {
            Some((s, u)) if s.chars().count() > 1 => (s, u),
            Some(_) => (String::new(), name.to_owned()),
            None => return None,
        };
        if scheme == "data" {
            let comma = url.find(',')?;
            let kind = match url[..comma].find(';') {
                Some(semi) => &url[..semi],
                None => &url[..comma],
            };
            return Some(if kind.contains('=') || !kind.contains('/') {
                "text/plain".to_owned()
            } else {
                kind.to_owned()
            });
        }
        let (mut base, mut ext) = {
            let (b, e) = splitext(&url);
            (b.to_owned(), e.to_owned())
        };
        while let Some(rep) = self.suffixes.get(&ext.to_lowercase()) {
            let joined = format!("{base}{rep}");
            let (b, e) = splitext(&joined);
            let (b, e) = (b.to_owned(), e.to_owned());
            base = b;
            ext = e;
        }
        if self.encodings.contains_key(&ext) {
            ext = splitext(&base).1.to_owned();
        }
        self.types.get(&ext.to_lowercase()).cloned()
    }
}

/// What httpx puts in the file part's `Content-Type`: the guess on this host, else `application/octet-stream`.
#[must_use]
pub fn content_type_of(filename: &str) -> String {
    static DB: OnceLock<MimeDb> = OnceLock::new();
    DB.get_or_init(|| MimeDb::from_files(&KNOWN_FILES))
        .guess_type(filename)
        .unwrap_or_else(|| "application/octet-stream".to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d() -> MimeDb {
        MimeDb::defaults()
    }

    #[test]
    fn defaults_are_pythons_without_any_file() {
        // 3.12.3 knows these on its own; `.md`, `.log`, `.docx`, `.heic`, `.flac`... come from the host's file
        assert_eq!(d().guess_type("a.PNG").as_deref(), Some("image/png"));
        assert_eq!(d().guess_type("a.py").as_deref(), Some("text/x-python"));
        assert_eq!(d().guess_type("a.webp"), None);
        assert_eq!(
            d().guess_type("a.tar.gz").as_deref(),
            Some("application/x-tar")
        );
        assert_eq!(
            d().guess_type("a.tgz").as_deref(),
            Some("application/x-tar")
        );
        assert_eq!(d().guess_type("a.svgz").as_deref(), Some("image/svg+xml"));
        assert_eq!(d().guess_type("noext"), None);
        assert_eq!(d().guess_type(".bashrc"), None);
    }

    #[test]
    fn a_later_file_replaces_an_earlier_entry_and_comments_end_the_line() {
        let mut db = d();
        db.read_text(
            "# a comment\n\ntext/markdown md markdown # trailing\napplication/x-weird\tfoo\n\
             image/png jpg\nimage/x#not ext\n",
        );
        assert_eq!(db.guess_type("a.md").as_deref(), Some("text/markdown"));
        assert_eq!(
            db.guess_type("a.markdown").as_deref(),
            Some("text/markdown")
        );
        assert_eq!(
            db.guess_type("a.FOO").as_deref(),
            Some("application/x-weird")
        );
        assert_eq!(
            db.guess_type("a.jpg").as_deref(),
            Some("image/png"),
            "replaced"
        );
        assert_eq!(db.guess_type("a.not"), None, "a word with # ends the line");
    }

    #[test]
    fn the_name_goes_through_urlparse_as_in_3_12_3() {
        let db = d();
        // a scheme of more than one letter: only the path counts
        assert_eq!(db.guess_type("ab:c.png").as_deref(), Some("image/png"));
        assert_eq!(
            db.guess_type("ab:c.png?x=.txt").as_deref(),
            Some("image/png")
        );
        assert_eq!(db.guess_type("ab:c.png#.txt").as_deref(), Some("image/png"));
        assert_eq!(db.guess_type("ab:c.txt").as_deref(), Some("text/plain"));
        // one letter is a drive, not a scheme: the whole name is the path
        assert_eq!(db.guess_type("a:b.txt").as_deref(), Some("text/plain"));
        assert_eq!(db.guess_type("a?b.png").as_deref(), Some("image/png"));
        assert_eq!(
            db.guess_type("data:text/x,foo.png").as_deref(),
            Some("text/x")
        );
        assert_eq!(db.guess_type("data:foo.png"), None);
    }
}
