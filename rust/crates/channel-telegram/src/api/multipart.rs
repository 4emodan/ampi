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

/// The `Content-Type` of a file part: a small table by extension (httpx asks Python's `mimetypes`, which knows
/// more; Telegram does not care), else `application/octet-stream`.
#[must_use]
pub fn mime_of(filename: &str) -> &'static str {
    let ext = filename
        .rsplit_once('.')
        .map_or_else(String::new, |(_, e)| e.to_ascii_lowercase());
    match ext.as_str() {
        "txt" | "log" | "md" => "text/plain",
        "html" | "htm" => "text/html",
        "csv" => "text/csv",
        "json" => "application/json",
        "xml" => "application/xml",
        "pdf" => "application/pdf",
        "zip" => "application/zip",
        "gz" => "application/gzip",
        "tar" => "application/x-tar",
        "jpg" | "jpeg" => "image/jpeg",
        "png" => "image/png",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "svg" => "image/svg+xml",
        "mp3" => "audio/mpeg",
        "ogg" | "oga" => "audio/ogg",
        "wav" => "audio/x-wav",
        "mp4" => "video/mp4",
        "mov" => "video/quicktime",
        "webm" => "video/webm",
        _ => "application/octet-stream",
    }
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

/// A form value in a header parameter: `"` and line breaks percent-escaped (as httpx does).
fn quoted(s: &str) -> String {
    s.replace('"', "%22")
        .replace('\r', "%0D")
        .replace('\n', "%0A")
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
    body.extend_from_slice(
        format!(
            "--{b}\r\nContent-Disposition: form-data; name=\"{}\"; filename=\"{}\"\r\nContent-Type: {}\r\n\r\n",
            quoted(&file.field),
            quoted(&file.filename),
            mime_of(&file.filename)
        )
        .as_bytes(),
    );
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
}
