//! Small pure helpers: the `/ampi/` prefix, percent-encoding, time text, form pairs and validators.

/// nginx strips `/ampi/` from the path, and `base-uri 'none'` forbids `<base>`, so every href, form
/// action and `Location` is absolute with this prefix (P3). It is the only place the prefix is written.
pub const PREFIX: &str = "/ampi";

/// `/ampi` + `path` (`path` starts with `/`).
pub fn url(path: &str) -> String {
    format!("{PREFIX}{path}")
}

/// Percent-encodes everything except RFC 3986 unreserved characters, so a value can sit in a query
/// string whatever it holds (`&`, `#`, `?`, `"`, space, `javascript:`, non-ASCII).
pub fn enc(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 8);
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(char::from(b));
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// `/ampi/PATH?k=v&k=v`, skipping empty values.
pub fn link(path: &str, query: &[(&str, &str)]) -> String {
    let mut out = url(path);
    let mut sep = '?';
    for (k, v) in query {
        if !v.is_empty() {
            out.push(sep);
            out.push_str(k);
            out.push('=');
            out.push_str(&enc(v));
            sep = '&';
        }
    }
    out
}

/// Ordered `key=value` pairs of a query string or a form body (percent- and plus-decoded).
pub fn pairs(raw: &[u8]) -> Option<Vec<(String, String)>> {
    serde_urlencoded::from_bytes::<Vec<(String, String)>>(raw).ok()
}

/// The first value of `key`.
pub fn first<'a>(pairs: &'a [(String, String)], key: &str) -> Option<&'a str> {
    pairs
        .iter()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v.as_str())
}

/// True if some key occurs twice.
pub fn has_duplicates(pairs: &[(String, String)]) -> bool {
    let mut seen = std::collections::HashSet::new();
    pairs.iter().any(|(k, _)| !seen.insert(k.as_str()))
}

/// `before` is passed on only as one to fifteen digits (dash.py's rule).
pub fn before(s: &str) -> Option<i64> {
    if (1..=15).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_digit()) {
        s.parse().ok()
    } else {
        None
    }
}

/// A session key or CSRF-bearing token: 43 characters of `[A-Za-z0-9_-]` (the sign-in key's shape).
pub fn is_key(s: &str) -> bool {
    web_session::cookie::is_session_token(s)
}

/// `[a-z0-9][a-z0-9_-]{0,max-1}`
fn ident(s: &str, max: usize) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= max
        && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-'))
}

/// The shape of a scope (permissions.py's `SCOPE_RE`): used for the pairing of a watcher with the
/// topics of its own chat, never to decide what is sent (the daemon decides that).
pub fn profile_of(scope: &str) -> Option<&str> {
    let rest = scope
        .strip_prefix("topic:")
        .or_else(|| scope.strip_prefix("watcher:"))?;
    let profile = rest.split('/').next()?;
    ident(profile, 32).then_some(profile)
}

/// Android package names, as phone.js: `com.example.app`.
pub fn is_package(s: &str) -> bool {
    let mut parts = s.split('.');
    let Some(first) = parts.next() else {
        return false;
    };
    let word = |p: &str, max: usize| {
        !p.is_empty() && p.len() <= max && p.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
    };
    if !first
        .as_bytes()
        .first()
        .is_some_and(u8::is_ascii_alphabetic)
        || !word(first, 61)
    {
        return false;
    }
    let rest: Vec<&str> = parts.collect();
    (1..=8).contains(&rest.len()) && rest.iter().all(|p| word(p, 60))
}

// ---- time ---------------------------------------------------------------------------------------

const MONTHS: [&str; 12] = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

/// (year, month 1-12, day 1-31) of a day count since 1970-01-01 (Howard Hinnant's algorithm).
fn civil(days: i64) -> (i64, usize, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, usize::try_from(month - 1).unwrap_or(0), day)
}

/// "never", "14:03 UTC" (today) or "7 Dec 14:03 UTC". The server knows no time zone of the owner.
pub fn when(t: Option<f64>, now: f64) -> String {
    let Some(t) = t.filter(|t| t.is_finite() && *t > 0.0) else {
        return "never".to_string();
    };
    // `as` saturates for out-of-range floats, which is all that is needed here.
    #[allow(clippy::cast_possible_truncation)]
    let secs = t as i64;
    #[allow(clippy::cast_possible_truncation)]
    let today = (now as i64).div_euclid(86_400);
    let day = secs.div_euclid(86_400);
    let rest = secs.rem_euclid(86_400);
    let hm = format!("{:02}:{:02} UTC", rest / 3600, rest % 3600 / 60);
    if day == today {
        return hm;
    }
    let (y, m, d) = civil(day);
    let month = MONTHS.get(m).copied().unwrap_or("?");
    if civil(today).0 == y {
        format!("{d} {month} {hm}")
    } else {
        format!("{d} {month} {y} {hm}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encodes_everything_but_unreserved() {
        assert_eq!(enc("a b&c#d?e\"f"), "a%20b%26c%23d%3Fe%22f");
        assert_eq!(enc("javascript:alert(1)"), "javascript%3Aalert%281%29");
        assert_eq!(enc("\u{e9}"), "%C3%A9");
    }

    #[test]
    fn before_is_digits_only() {
        assert_eq!(before("123"), Some(123));
        assert_eq!(before(""), None);
        assert_eq!(before("1234567890123456"), None);
        assert_eq!(before("-1"), None);
        assert_eq!(before("1e5"), None);
    }

    #[test]
    fn packages() {
        assert!(is_package("com.wolt.android"));
        assert!(!is_package("com"));
        assert!(!is_package("1com.x"));
        assert!(!is_package("com..x"));
        assert!(!is_package("com.x y"));
    }

    #[test]
    fn times() {
        assert_eq!(when(None, 0.0), "never");
        assert_eq!(when(Some(1_765_115_000.0), 1_765_115_100.0), "13:43 UTC");
        assert_eq!(
            when(Some(1_765_115_000.0), 1_766_000_000.0),
            "7 Dec 13:43 UTC"
        );
        assert_eq!(
            when(Some(1_765_115_000.0), 1_800_000_000.0),
            "7 Dec 2025 13:43 UTC"
        );
    }
}
