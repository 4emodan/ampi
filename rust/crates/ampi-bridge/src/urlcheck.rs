//! `config._telegram_api`'s checks (`config.py:78-92`), which lean on `urllib.parse.urlsplit` of Python 3.12.3.
//!
//! Only what the checks read is ported: how `urlsplit` cuts a `https://...` string into netloc, query and fragment
//! (after it removes tab, CR and LF), the `ValueError`s it raises for a bracketed host and for NFKC-unsafe
//! netlocs, and the `username`, `hostname` and `port` properties (the port is cast to an integer by `.port`, which
//! raises `ValueError` for a bad one).

use std::net::Ipv6Addr;
use std::str::FromStr;

use pytext::chars;

/// The non-ASCII characters whose NFKC form holds one of `/ ? # @ :` (`urllib.parse._checknetloc`). Generated from
/// Python 3.12.3's `unicodedata` (Unicode 15.0.0) by `tests/vectors/gen_config_vectors.py`, which also writes the list
/// into `config_cases.json`; a test compares the two.
pub const NFKC_NETLOC_CHARS: [char; 19] = [
    '\u{2047}', '\u{2048}', '\u{2049}', '\u{2100}', '\u{2101}', '\u{2105}', '\u{2106}', '\u{2a74}',
    '\u{fe13}', '\u{fe16}', '\u{fe55}', '\u{fe56}', '\u{fe5f}', '\u{fe6b}', '\u{ff03}', '\u{ff0f}',
    '\u{ff1a}', '\u{ff1f}', '\u{ff20}',
];

/// What the check needs of `urlsplit(raw)`.
struct Split {
    netloc: String,
    query: String,
    fragment: String,
}

/// `urlsplit(raw)`; `Err` is the `ValueError`.
fn urlsplit(raw: &str) -> Result<Split, ()> {
    // `url = url.replace(c, "")` for tab, CR, LF
    let url: String = raw
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    // the scheme: "https" (raw starts with "https://", and no earlier ":" can be there)
    let after_scheme = url.split_once(':').map_or(url.as_str(), |(_, r)| r);
    let (netloc, rest) = if let Some(r) = after_scheme.strip_prefix("//") {
        let end = r.find(['/', '?', '#']).unwrap_or(r.len());
        (&r[..end], &r[end..])
    } else {
        ("", after_scheme)
    };
    if (netloc.contains('[') && !netloc.contains(']'))
        || (netloc.contains(']') && !netloc.contains('['))
    {
        return Err(());
    }
    if netloc.contains('[') && netloc.contains(']') {
        let bracketed = netloc.split_once('[').map_or("", |(_, r)| r);
        let bracketed = bracketed.split_once(']').map_or(bracketed, |(a, _)| a);
        check_bracketed_host(bracketed)?;
    }
    let (rest, fragment) = match rest.split_once('#') {
        Some((a, b)) => (a, b),
        None => (rest, ""),
    };
    let query = rest.split_once('?').map_or("", |(_, q)| q);
    check_netloc(netloc)?;
    Ok(Split {
        netloc: netloc.to_owned(),
        query: query.to_owned(),
        fragment: fragment.to_owned(),
    })
}

/// `urllib.parse._check_bracketed_host`: an IPv6 address (with an optional `%scope`) or an IPvFuture.
fn check_bracketed_host(host: &str) -> Result<(), ()> {
    if let Some(rest) = host.strip_prefix('v') {
        // `\Av[a-fA-F0-9]+\..+\Z`; `.` does not match a newline
        let hex = rest.chars().take_while(char::is_ascii_hexdigit).count();
        let after = &rest[hex..];
        return if hex > 0 && after.starts_with('.') && after.len() > 1 && !after[1..].contains('\n')
        {
            Ok(())
        } else {
            Err(())
        };
    }
    // ipaddress.ip_address: an IPv4 address in brackets is refused too, so only IPv6 passes
    let (addr, scope) = match host.split_once('%') {
        Some((a, s)) => (a, Some(s)),
        None => (host, None),
    };
    if let Some(s) = scope
        && (s.is_empty() || s.contains('%'))
    {
        return Err(());
    }
    if !addr.contains(':') {
        return Err(());
    }
    Ipv6Addr::from_str(addr).map(|_| ()).map_err(|_| ())
}

/// `urllib.parse._checknetloc`.
fn check_netloc(netloc: &str) -> Result<(), ()> {
    if netloc.is_ascii() {
        return Ok(());
    }
    if netloc.chars().any(|c| NFKC_NETLOC_CHARS.contains(&c)) {
        return Err(());
    }
    Ok(())
}

/// `(hostname, port)` text of `SplitResult._hostinfo` (the hostname before `.lower()`).
fn hostinfo(netloc: &str) -> (Option<String>, Option<String>) {
    let hostinfo = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let (host, port) = if let Some((_, bracketed)) = hostinfo.split_once('[') {
        let (host, after) = bracketed
            .split_once(']')
            .map_or((bracketed, ""), |(a, b)| (a, b));
        let port = after.split_once(':').map_or("", |(_, p)| p);
        (host, port)
    } else {
        hostinfo
            .split_once(':')
            .map_or((hostinfo, ""), |(h, p)| (h, p))
    };
    let host = (!host.is_empty()).then(|| host.to_owned());
    let port = (!port.is_empty()).then(|| port.to_owned());
    (host, port)
}

/// `parts.port`: `Err` is the `ValueError` (not digits, or beyond 65535).
fn port_ok(port: Option<&str>) -> bool {
    let Some(p) = port else { return true };
    // `port.isdigit() and port.isascii()`: ASCII digits only
    if !p.bytes().all(|b| b.is_ascii_digit()) || p.is_empty() {
        return false;
    }
    let digits = p.trim_start_matches('0');
    digits.len() < 5 || (digits.len() == 5 && digits <= "65535")
}

/// The verdict of `_telegram_api` for a string that starts with `https://`.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum UrlVerdict {
    /// Accepted.
    Ok,
    /// `telegram_api is not a valid URL` (`urlsplit` or `.port` raised `ValueError`).
    NotValid,
    /// `telegram_api must be https://HOST[:PORT][/PATH], without credentials, query or spaces`.
    Refused,
}

/// Runs the checks of `_telegram_api` after the `https://` prefix test.
#[must_use]
pub fn check(raw: &str) -> UrlVerdict {
    let Ok(parts) = urlsplit(raw) else {
        return UrlVerdict::NotValid;
    };
    let (host, port) = hostinfo(&parts.netloc);
    if !port_ok(port.as_deref()) {
        return UrlVerdict::NotValid;
    }
    let has_user = parts.netloc.contains('@');
    if host.is_none()
        || has_user
        || !parts.query.is_empty()
        || !parts.fragment.is_empty()
        || raw.chars().any(chars::re_space_char)
    {
        return UrlVerdict::Refused;
    }
    UrlVerdict::Ok
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verdicts() {
        assert_eq!(check("https://api.telegram.org"), UrlVerdict::Ok);
        assert_eq!(check("https://127.0.0.1:8443/x"), UrlVerdict::Ok);
        assert_eq!(check("https://[::1]:8443"), UrlVerdict::Ok);
        assert_eq!(
            check("https://host?"),
            UrlVerdict::Ok,
            "an empty query is falsy"
        );
        assert_eq!(check("https://host#"), UrlVerdict::Ok);
        assert_eq!(check("https://host:99999"), UrlVerdict::NotValid);
        assert_eq!(check("https://host:x"), UrlVerdict::NotValid);
        assert_eq!(check("https://[::1"), UrlVerdict::NotValid);
        assert_eq!(check("https://u@host"), UrlVerdict::Refused);
        assert_eq!(check("https://"), UrlVerdict::Refused);
        assert_eq!(check("https://host/a b"), UrlVerdict::Refused);
        assert_eq!(check("https://host/?q=1"), UrlVerdict::Refused);
    }
}
