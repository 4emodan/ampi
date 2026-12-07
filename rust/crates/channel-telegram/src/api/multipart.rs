//! `multipart/form-data`, hand-rolled (design 6.5; no multipart crate). Python builds it with httpx
//! (`telegram.py:48-53, 172-183`): the plain fields first, in the order of the params dict, then the one file part
//! with the file's original name. Telegram methods that take files here are `sendDocument` and `sendPhoto`.

use std::collections::hash_map::RandomState;
use std::hash::{BuildHasher, Hasher};

/// The one file of a request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FilePart {
    /// The form field (`document` or `photo`).
    pub field: String,
    /// The file's name as the server sees it (`path.name`).
    pub filename: String,
    /// The bytes.
    pub bytes: Vec<u8>,
}

/// A finished body and its `Content-Type`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Multipart {
    /// `multipart/form-data; boundary=...`.
    pub content_type: String,
    /// The body.
    pub body: Vec<u8>,
}

/// The `Content-Type` of a file part: what Python's `mimetypes.guess_type` says on this host, else
/// `application/octet-stream` (see [`super::mime`]: the server's `/etc/mime.types` decides, as it does for Python).
#[must_use]
pub fn mime_of(filename: &str) -> String {
    super::mime::content_type_of(filename)
}

/// A random boundary of 32 hex digits (from the standard library's randomly keyed hasher; nothing depends on it
/// being unpredictable, only on it not occurring in the body).
fn boundary() -> String {
    let mut out = String::new();
    for _ in 0..2 {
        let mut h = RandomState::new().build_hasher();
        h.write_u8(0);
        out.push_str(&format!("{:016x}", h.finish()));
    }
    out
}

fn contains(hay: &[u8], needle: &[u8]) -> bool {
    !needle.is_empty() && hay.windows(needle.len()).any(|w| w == needle)
}

/// A form value in a header parameter, as httpx 0.28.1's `_format_form_param` writes it
/// (`_HTML5_FORM_ENCODING_REPLACEMENTS`): `"` is `%22`, a backslash is doubled, and every control character from
/// U+0000 to U+001F except ESC (U+001B) is `%XX` in upper case. Nothing else changes (DEL and non-ASCII stay).
fn quoted(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '"' => out.push_str("%22"),
            '\\' => out.push_str("\\\\"),
            '\u{1b}' => out.push(c),
            c if c <= '\u{1f}' => out.push_str(&format!("%{:02X}", u32::from(c))),
            c => out.push(c),
        }
    }
    out
}

/// Builds the body: `fields` (name, value) in order, then `file`.
#[must_use]
pub fn build(fields: &[(String, String)], file: &FilePart) -> Multipart {
    let mut b = boundary();
    while contains(&file.bytes, b.as_bytes()) || fields.iter().any(|(_, v)| v.contains(&b)) {
        b = boundary();
    }
    let mut body: Vec<u8> = Vec::with_capacity(file.bytes.len() + 512);
    for (name, value) in fields {
        body.extend_from_slice(
            format!(
                "--{b}\r\nContent-Disposition: form-data; name=\"{}\"\r\n\r\n{value}\r\n",
                quoted(name)
            )
            .as_bytes(),
        );
    }
    // httpx: the `filename` parameter and the `Content-Type` header exist only for a name that is not empty
    let head = if file.filename.is_empty() {
        format!(
            "--{b}\r\nContent-Disposition: form-data; name=\"{}\"\r\n\r\n",
            quoted(&file.field)
        )
    } else {
        format!(
            "--{b}\r\nContent-Disposition: form-data; name=\"{}\"; filename=\"{}\"\r\nContent-Type: {}\r\n\r\n",
            quoted(&file.field),
            quoted(&file.filename),
            mime_of(&file.filename)
        )
    };
    body.extend_from_slice(head.as_bytes());
    body.extend_from_slice(&file.bytes);
    body.extend_from_slice(format!("\r\n--{b}--\r\n").as_bytes());
    Multipart {
        content_type: format!("multipart/form-data; boundary={b}"),
        body,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn file() -> FilePart {
        FilePart {
            field: "document".into(),
            filename: "notes \"a\".txt".into(),
            bytes: b"line1\r\nline2\n--not-a-boundary".to_vec(),
        }
    }

    #[test]
    fn body_has_fields_first_then_the_file_with_its_name() {
        let m = build(
            &[
                ("chat_id".into(), "-1001".into()),
                ("message_thread_id".into(), "7".into()),
            ],
            &file(),
        );
        let b = m
            .content_type
            .strip_prefix("multipart/form-data; boundary=")
            .unwrap_or("");
        assert_eq!(b.len(), 32);
        let want = format!(
            "--{b}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n-1001\r\n\
             --{b}\r\nContent-Disposition: form-data; name=\"message_thread_id\"\r\n\r\n7\r\n\
             --{b}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"notes %22a%22.txt\"\r\n\
             Content-Type: text/plain\r\n\r\nline1\r\nline2\n--not-a-boundary\r\n--{b}--\r\n"
        );
        assert_eq!(String::from_utf8_lossy(&m.body), want);
    }

    #[test]
    fn unknown_extension_is_octet_stream_and_boundary_is_not_in_the_file() {
        assert_eq!(mime_of("x"), "application/octet-stream");
        assert_eq!(mime_of("a.PNG"), "image/png");
        let m = build(&[], &file());
        let b = m.content_type.rsplit('=').next().unwrap_or("").to_owned();
        assert!(!contains(&file().bytes, b.as_bytes()));
    }

    #[test]
    fn form_params_are_escaped_as_httpx_0_28_1_does() {
        // `_HTML5_FORM_ENCODING_REPLACEMENTS`: `"`, a backslash, and U+0000..U+001F except ESC
        assert_eq!(quoted("a\\b"), "a\\\\b");
        assert_eq!(quoted("q\"uote"), "q%22uote");
        assert_eq!(quoted("tab\there"), "tab%09here");
        assert_eq!(quoted("n\u{0}\u{1}\u{a}\u{d}\u{1f}"), "n%00%01%0A%0D%1F");
        assert_eq!(
            quoted("esc\u{1b}"),
            "esc\u{1b}",
            "ESC is the one control character left alone"
        );
        assert_eq!(quoted("del\u{7f} caf\u{e9}"), "del\u{7f} caf\u{e9}");
        // every code point of the table, in order, against the table's own text
        for c in 0u32..=0x1f {
            let ch = char::from_u32(c).unwrap_or('\0');
            let want = if c == 0x1b {
                ch.to_string()
            } else {
                format!("%{c:02X}")
            };
            assert_eq!(quoted(&ch.to_string()), want, "U+{c:04X}");
        }
    }

    /// The header block of a file part, byte for byte as httpx 0.28.1 renders it (`FileField.render_headers`, run
    /// on the WSL host with Python 3.12.3). The content types come from that host's `/etc/mime.types` (and Python's
    /// built-in table): on a host whose file differs they differ, for Python as for this, so the test is skipped
    /// there.
    #[test]
    fn file_part_headers_match_httpx_on_the_wsl_host() {
        if !std::path::Path::new("/etc/mime.types").is_file() {
            return;
        }
        let rows: &[(&str, &str)] = &[
            (
                "a\\b.txt",
                "Content-Disposition: form-data; name=\"document\"; filename=\"a\\\\b.txt\"\r\nContent-Type: text/plain\r\n\r\n",
            ),
            (
                "tab\there.md",
                "Content-Disposition: form-data; name=\"document\"; filename=\"tab%09here.md\"\r\nContent-Type: text/markdown\r\n\r\n",
            ),
            (
                "q\"uote.log",
                "Content-Disposition: form-data; name=\"document\"; filename=\"q%22uote.log\"\r\nContent-Type: application/octet-stream\r\n\r\n",
            ),
            (
                "x.webp",
                "Content-Disposition: form-data; name=\"document\"; filename=\"x.webp\"\r\nContent-Type: application/octet-stream\r\n\r\n",
            ),
            (
                "r.docx",
                "Content-Disposition: form-data; name=\"document\"; filename=\"r.docx\"\r\nContent-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document\r\n\r\n",
            ),
            (
                "s.py",
                "Content-Disposition: form-data; name=\"document\"; filename=\"s.py\"\r\nContent-Type: text/x-python\r\n\r\n",
            ),
            (
                "p.heic",
                "Content-Disposition: form-data; name=\"document\"; filename=\"p.heic\"\r\nContent-Type: image/heic\r\n\r\n",
            ),
            (
                "m.flac",
                "Content-Disposition: form-data; name=\"document\"; filename=\"m.flac\"\r\nContent-Type: audio/flac\r\n\r\n",
            ),
            (
                "n\u{0}ul.txt",
                "Content-Disposition: form-data; name=\"document\"; filename=\"n%00ul.txt\"\r\nContent-Type: text/plain\r\n\r\n",
            ),
            (
                "esc\u{1b}.txt",
                "Content-Disposition: form-data; name=\"document\"; filename=\"esc\u{1b}.txt\"\r\nContent-Type: text/plain\r\n\r\n",
            ),
            (
                "new\nline.md",
                "Content-Disposition: form-data; name=\"document\"; filename=\"new%0Aline.md\"\r\nContent-Type: text/markdown\r\n\r\n",
            ),
            (
                "cr\rlf.md",
                "Content-Disposition: form-data; name=\"document\"; filename=\"cr%0Dlf.md\"\r\nContent-Type: text/markdown\r\n\r\n",
            ),
            (
                "del\u{7f}.txt",
                "Content-Disposition: form-data; name=\"document\"; filename=\"del\u{7f}.txt\"\r\nContent-Type: text/plain\r\n\r\n",
            ),
            (
                "bs\u{8}\u{b}\u{c}.txt",
                "Content-Disposition: form-data; name=\"document\"; filename=\"bs%08%0B%0C.txt\"\r\nContent-Type: text/plain\r\n\r\n",
            ),
            (
                "u\u{1f}\u{1c}.txt",
                "Content-Disposition: form-data; name=\"document\"; filename=\"u%1F%1C.txt\"\r\nContent-Type: text/plain\r\n\r\n",
            ),
            (
                "caf\u{e9} \u{2603}.md",
                "Content-Disposition: form-data; name=\"document\"; filename=\"caf\u{e9} \u{2603}.md\"\r\nContent-Type: text/markdown\r\n\r\n",
            ),
            (
                "\\\"both.png",
                "Content-Disposition: form-data; name=\"document\"; filename=\"\\\\%22both.png\"\r\nContent-Type: image/png\r\n\r\n",
            ),
            (
                "",
                "Content-Disposition: form-data; name=\"document\"\r\n\r\n",
            ),
        ];
        for (name, want) in rows {
            let m = build(
                &[],
                &FilePart {
                    field: "document".into(),
                    filename: (*name).into(),
                    bytes: b"x".to_vec(),
                },
            );
            let b = m.content_type.rsplit('=').next().unwrap_or("").to_owned();
            let want = format!("--{b}\r\n{want}x\r\n--{b}--\r\n");
            assert_eq!(String::from_utf8_lossy(&m.body), want, "{name:?}");
        }
    }

    /// `mimetypes.guess_type(name)[0]` of Python 3.12.3 on the WSL host, by name (see the test above for why it is
    /// host-bound).
    #[test]
    fn content_types_match_python_on_the_wsl_host() {
        if !std::path::Path::new("/etc/mime.types").is_file() {
            return;
        }
        let rows: &[(&str, Option<&str>)] = &[
            ("a.md", Some("text/markdown")),
            ("a.log", None),
            ("a.webp", None),
            (
                "a.docx",
                Some("application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            ),
            ("a.py", Some("text/x-python")),
            ("a.heic", Some("image/heic")),
            ("a.flac", Some("audio/flac")),
            ("a.txt", Some("text/plain")),
            ("a.TXT", Some("text/plain")),
            ("a.json", Some("application/json")),
            ("a.csv", Some("text/csv")),
            ("a.xml", Some("application/xml")),
            ("a.pdf", Some("application/pdf")),
            ("a.zip", Some("application/zip")),
            ("a.mp3", Some("audio/mpeg")),
            ("a.ogg", Some("audio/ogg")),
            ("a.mp4", Some("video/mp4")),
            ("a.mov", Some("video/quicktime")),
            ("a.svg", Some("image/svg+xml")),
            ("a.jpeg", Some("image/jpeg")),
            ("a.jpg", Some("image/jpeg")),
            ("a.png", Some("image/png")),
            ("a.gif", Some("image/gif")),
            ("a.odt", Some("application/vnd.oasis.opendocument.text")),
            (
                "a.xlsx",
                Some("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ),
            (
                "a.pptx",
                Some("application/vnd.openxmlformats-officedocument.presentationml.presentation"),
            ),
            ("a.7z", Some("application/x-7z-compressed")),
            ("a.rar", Some("application/rar")),
            ("a.apk", Some("application/vnd.android.package-archive")),
            ("a.yaml", None),
            ("a.yml", None),
            ("a.toml", None),
            ("a.sh", Some("text/x-sh")),
            ("a.ts", Some("video/MP2T")),
            ("a.rs", None),
            ("a.js", Some("application/javascript")),
            ("a.css", Some("text/css")),
            ("a.sql", Some("application/x-sql")),
            ("a.ipynb", None),
            ("a.epub", Some("application/epub+zip")),
            ("a.m4a", Some("audio/mpeg")),
            ("a.opus", Some("audio/ogg")),
            ("a.wav", Some("audio/x-wav")),
            ("a.avif", Some("image/avif")),
            ("a.tiff", Some("image/tiff")),
            ("a.bmp", Some("image/x-ms-bmp")),
            ("a.ico", Some("image/vnd.microsoft.icon")),
            ("a.heif", Some("image/heif")),
            ("a.mkv", Some("video/x-matroska")),
            ("a.avi", Some("video/x-msvideo")),
            ("a.webm", Some("video/webm")),
            ("a.gz", None),
            ("a.tgz", Some("application/x-tar")),
            ("a.tar", Some("application/x-tar")),
            ("a.html", Some("text/html")),
            ("a.htm", Some("text/html")),
            ("a.xz", None),
            ("a.bz2", None),
            ("a.Z", None),
            ("a.svgz", Some("image/svg+xml")),
            ("noext", None),
            ("a.", None),
            (".hidden", None),
            ("..", None),
            ("a.tar.gz", Some("application/x-tar")),
            ("a.TAR.GZ", Some("application/gzip")),
            ("a.txt.gz", Some("text/plain")),
            ("a:b.txt", Some("text/plain")),
            ("ab:c.txt", Some("text/plain")),
            ("x?.png", Some("image/png")),
            ("x#.png", Some("image/png")),
            ("ab:c.png?x=.txt", Some("image/png")),
            ("a;b.png", Some("image/png")),
            ("http:x.png;p.txt", Some("image/png")),
            ("x .md", Some("text/markdown")),
            (" lead.md", Some("text/markdown")),
            ("tab\there.md", Some("text/markdown")),
            ("data:text/x,foo.png", Some("text/x")),
            ("data:foo.png", None),
            ("ab:", None),
            (":x.png", Some("image/png")),
            ("1a:x.png", Some("image/png")),
            ("a+b:x.png", Some("image/png")),
            ("\u{e9}.md", Some("text/markdown")),
            ("\u{dc}n\u{ef}.PNG", Some("image/png")),
            ("x.MD", Some("text/markdown")),
        ];
        for (name, want) in rows {
            assert_eq!(
                mime_of(name),
                want.unwrap_or("application/octet-stream"),
                "{name:?}"
            );
        }
    }
}
