//! What Python 3.12.3 did with a pattern (`gen_python_syntax.py`), and the comparison with `PyRegex`.

use pytext::{ErrorKind, PyRegex};

/// Span of every group (group 0 first), `None` for a group that did not take part.
pub type Spans = Option<&'static [Option<(usize, usize)>]>;
/// A text, the result of `search` and the result of `fullmatch`.
pub type Run = (&'static str, Spans, Spans);

#[derive(Debug)]
pub enum Want {
    /// The exception type (`error`, `OverflowError`, `ValueError`), its message and the position of an `re.error`.
    Err(&'static str, &'static str, Option<usize>),
    /// The number of groups, the group names with their numbers and the runs.
    Ok(usize, &'static [(&'static str, usize)], &'static [Run]),
}

/// Python accepts the pattern and `PyRegex` refuses it for a reason of `KNOWN_DIFFERENCES`.
pub const KNOWN_REFUSALS: &[&str] = &[
    "a backreference under re.I",
    "a capturing group that can match empty",
    "a capturing group that a pass of a possessive loop",
    "a conditional on a group that is still open",
    "\\N{",
    "re.T (",
    "too many groups",
    "pattern nests groups too deeply",
];

#[derive(Debug, PartialEq, Eq)]
pub enum Verdict {
    /// `PyRegex` and Python agree.
    Same,
    /// Python accepts the pattern (or refuses it for a reason only the name table knows); `PyRegex` says it is
    /// a known difference.
    Refused(String),
}

fn spans_of(m: &pytext::PyMatch<'_>, groups: usize) -> Vec<Option<(usize, usize)>> {
    (0..=groups).map(|i| m.group_span(i)).collect()
}

/// The start of a long translated pattern, for a failure message.
fn short(s: impl std::fmt::Display) -> String {
    let s = s.to_string();
    match s.char_indices().nth(160) {
        Some((i, _)) => format!("{}...", &s[..i]),
        None => s,
    }
}

/// Compares `PyRegex` with what Python did; `Err` describes the difference.
pub fn check(pattern: &str, flags: u32, want: &Want) -> Result<Verdict, String> {
    let got = PyRegex::from_flag_bits(pattern, flags);
    let here = format!("{pattern:?} flags {flags}");
    match (want, got) {
        (Want::Err(exc, msg, pos), Err(e)) => {
            if e.kind == ErrorKind::Unsupported && e.message.starts_with("\\N{") {
                return Ok(Verdict::Refused(e.message));
            }
            if e.python_type() != Some(*exc) || e.message != *msg || e.position != *pos {
                // The name table is not built in, so a `\N{..}` Python reports as an undefined name (or fails
                // on) is parsed here without being checked, and a later error of the pattern can come first.
                if pattern.contains("\\N{") && msg.starts_with("undefined character name") {
                    return Ok(Verdict::Refused(e.message));
                }
                return Err(format!(
                    "{here}: Python raises {exc} {msg:?} at {pos:?}, got {:?} {:?} at {:?}",
                    e.kind, e.message, e.position
                ));
            }
            Ok(Verdict::Same)
        }
        (Want::Err(exc, msg, pos), Ok(_)) => Err(format!(
            "{here}: Python raises {exc} {msg:?} at {pos:?}, PyRegex accepts it"
        )),
        (Want::Ok(..), Err(e)) => {
            let known = (e.kind == ErrorKind::Unsupported
                && KNOWN_REFUSALS.iter().any(|k| e.message.starts_with(k)))
                || (e.kind == ErrorKind::Engine && e.message.starts_with("pattern too large"));
            if known {
                return Ok(Verdict::Refused(e.message));
            }
            Err(format!(
                "{here}: Python accepts it, got {:?} {:?} at {:?}",
                e.kind, e.message, e.position
            ))
        }
        (Want::Ok(groups, names, runs), Ok(re)) => {
            if re.group_count() != *groups {
                return Err(format!(
                    "{here}: {groups} groups in Python, {} here",
                    re.group_count()
                ));
            }
            for &(name, index) in *names {
                if re.group_index(name) != Some(index) {
                    return Err(format!("{here}: group name {name:?} is not group {index}"));
                }
            }
            for &(text, search, full) in *runs {
                let s = re
                    .search(text)
                    .map_err(|e| format!("{here} search {text:?}: {e}"))?;
                let s = s.map(|m| spans_of(&m, *groups));
                if s.as_deref() != search {
                    return Err(format!(
                        "{here} search {text:?}: Python {search:?}, here {s:?} (translated: {})",
                        short(re.translated())
                    ));
                }
                let f = re
                    .fullmatch(text)
                    .map_err(|e| format!("{here} fullmatch {text:?}: {e}"))?;
                let f = f.map(|m| spans_of(&m, *groups));
                if f.as_deref() != full {
                    return Err(format!(
                        "{here} fullmatch {text:?}: Python {full:?}, here {f:?} (translated: {})",
                        short(re.translated())
                    ));
                }
            }
            Ok(Verdict::Same)
        }
    }
}
