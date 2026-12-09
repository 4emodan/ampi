//! Helpers that bot logic shares with channels: UTF-16 length, `fit`, and the fallback to the main conversation
//! (S16, 19.3 and 19.4).

use std::future::Future;

use crate::error::{ErrorKind, HasKind};
use crate::ids::ConvKey;

/// `approvals.utf16_len` (`approvals.py:33`): the length in UTF-16 units, which is what Telegram counts.
#[must_use]
pub fn utf16_len(s: &str) -> usize {
    s.chars().map(char::len_utf16).sum()
}

/// `approvals.fit` (`approvals.py:37-43`): cut `text` to `limit` UTF-16 units, marking the cut with `\n[…cut]`.
/// The loop is Python's: it removes a twentieth of the code points at a time until the text is `limit - 12`
/// units or shorter, so the result is **not** the longest prefix that fits.
#[must_use]
pub fn fit(text: &str, limit: usize) -> String {
    if utf16_len(text) <= limit {
        return text.to_owned();
    }
    let mut chars: Vec<char> = text.chars().collect();
    let target = limit.saturating_sub(12);
    // Python's `text[: max(0, len(text) - max(1, len(text) // 20))]`
    while chars.iter().map(|c| c.len_utf16()).sum::<usize>() > target {
        let n = chars.len();
        let cut = n.saturating_sub((n / 20).max(1));
        chars.truncate(cut);
    }
    let mut out: String = chars.into_iter().collect();
    out.push_str("\n[…cut]");
    out
}

/// Runs `f(key)` and, if that is `Refused` and `key` is a thread, runs `f(main)` once with the main conversation of
/// the same chat (S16, 19.4). A deleted topic is `Refused` (Telegram answers 400), so this is the "the topic is
/// gone" fallback of `engine.py:158-166`, `approvals.py:238-247` and `permissions.py:288-298`.
///
/// The three Python uses differ and stay different: the engine's `send_chunked` with `links`/`social` kept; the
/// notices' `send_exact` with "only if a thread was given" (a key that is already main is not tried twice, here
/// and there); approvals and permissions with the card's own HTML fallback inside each attempt. The helper only
/// covers the retry.
///
/// # Errors
/// What `f` returns for the main conversation (or for the first attempt when it was not `Refused`, or `key` was
/// main).
pub async fn fallback_main<T, E, F, Fut>(key: &ConvKey, f: F) -> Result<T, E>
where
    E: HasKind,
    F: Fn(ConvKey) -> Fut,
    Fut: Future<Output = Result<T, E>>,
{
    match f(*key).await {
        Err(e) if e.kind() == ErrorKind::Refused && !key.is_main() => f(key.main_of()).await,
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::ChannelError;

    #[test]
    fn utf16_counts_units() {
        assert_eq!(utf16_len(""), 0);
        assert_eq!(utf16_len("abc"), 3);
        assert_eq!(utf16_len("é"), 1);
        assert_eq!(utf16_len("😀"), 2);
        assert_eq!(utf16_len("a😀b"), 4);
    }

    #[test]
    fn fit_matches_python_loop() {
        // Python: fit("x"*100, 50): len 100 > 50; loop until utf16 <= 38 removing len//20 each time.
        let s = "x".repeat(100);
        let out = fit(&s, 50);
        let mut n = 100usize;
        while n > 38 {
            n -= (n / 20).max(1);
        }
        assert_eq!(out, format!("{}\n[…cut]", "x".repeat(n)));
        assert_eq!(fit("short", 50), "short");
        assert_eq!(fit("", 0), "");
    }

    #[test]
    fn fit_counts_utf16_units() {
        let s = "😀".repeat(40); // 80 units
        let out = fit(&s, 60);
        assert!(utf16_len(&out) <= 60);
        assert!(out.ends_with("\n[…cut]"));
    }

    #[test]
    fn fit_with_a_limit_below_twelve_does_not_loop_forever() {
        let out = fit("abcdefghij", 5);
        assert_eq!(out, "\n[…cut]");
    }

    #[tokio::test]
    async fn fallback_runs_main_once_on_refused() {
        use std::sync::Mutex;
        let calls = Mutex::new(Vec::new());
        let thread = ConvKey::from_native(7, 3);
        let r: Result<u8, ChannelError> = fallback_main(&thread, |k| {
            calls.lock().map(|mut c| c.push(k)).ok();
            async move {
                if k.is_main() {
                    Ok(1)
                } else {
                    Err(ChannelError::new(ErrorKind::Refused, "m", "gone"))
                }
            }
        })
        .await;
        assert_eq!(r, Ok(1));
        assert_eq!(
            calls.lock().map(|c| c.clone()).unwrap_or_default(),
            vec![thread, ConvKey::from_native(7, 0)]
        );
    }

    #[tokio::test]
    async fn fallback_does_not_retry_other_kinds_or_main() {
        for (kind, key) in [
            (ErrorKind::Denied, ConvKey::from_native(7, 3)),
            (ErrorKind::Transient, ConvKey::from_native(7, 3)),
            (ErrorKind::Other, ConvKey::from_native(7, 3)),
            (ErrorKind::Refused, ConvKey::from_native(7, 0)),
        ] {
            let n = std::sync::atomic::AtomicUsize::new(0);
            let r: Result<u8, ChannelError> = fallback_main(&key, |_| {
                n.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                async move { Err(ChannelError::new(kind, "m", "x")) }
            })
            .await;
            assert!(r.is_err());
            assert_eq!(
                n.load(std::sync::atomic::Ordering::SeqCst),
                1,
                "{kind:?} {key}"
            );
        }
    }
}
