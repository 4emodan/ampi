//! Simple case mapping as Python's `re` uses it for `re.I` (`_sre.unicode_tolower`, `unicode_iscased`) and
//! the extra equivalences Python 3.12 adds on top (`re/_casefix.py`, `_EXTRA_CASES`).
//!
//! A character `ch` matches a cased literal `p` under `re.I` when `simple_lower(ch)` is `simple_lower(p)` or one
//! of `extra_cases(simple_lower(p))` (`re/_compiler.py`, `_compile`: LITERAL with `IN_UNI_IGNORE`). This is not
//! Unicode simple case folding, which the `regex` crate uses: Python has no fold for `ß`/`ẞ`-style pairs but
//! has `ı`/`i` and the Greek and Cyrillic variant letters below, so the regex translator builds explicit classes
//! from these functions instead of passing `(?i)` on.

use std::sync::OnceLock;

use crate::chars::is_unassigned;

/// `re/_casefix.py` `_EXTRA_CASES` of Python 3.12.3: lower-case code point to the other code points that
/// match it under `re.I` (printed from the server's Python; not derivable from the case mapping).
pub(crate) static EXTRA_CASES: &[(u32, &[u32])] = &[
    (105, &[305]),
    (115, &[383]),
    (181, &[956]),
    (305, &[105]),
    (383, &[115]),
    (837, &[953, 8126]),
    (912, &[8147]),
    (944, &[8163]),
    (946, &[976]),
    (949, &[1013]),
    (952, &[977]),
    (953, &[837, 8126]),
    (954, &[1008]),
    (956, &[181]),
    (960, &[982]),
    (961, &[1009]),
    (962, &[963]),
    (963, &[962]),
    (966, &[981]),
    (976, &[946]),
    (977, &[952]),
    (981, &[966]),
    (982, &[960]),
    (1008, &[954]),
    (1009, &[961]),
    (1013, &[949]),
    (1074, &[7296]),
    (1076, &[7297]),
    (1086, &[7298]),
    (1089, &[7299]),
    (1090, &[7300, 7301]),
    (1098, &[7302]),
    (1123, &[7303]),
    (7296, &[1074]),
    (7297, &[1076]),
    (7298, &[1086]),
    (7299, &[1089]),
    (7300, &[1090, 7301]),
    (7301, &[1090, 7300]),
    (7302, &[1098]),
    (7303, &[1123]),
    (7304, &[42571]),
    (7777, &[7835]),
    (7835, &[7777]),
    (8126, &[837, 953]),
    (8147, &[912]),
    (8163, &[944]),
    (42571, &[7304]),
    (64261, &[64262]),
    (64262, &[64261]),
];

/// The code points that match `lo` besides itself under `re.I` (`_EXTRA_CASES[lo]`), empty when none.
#[must_use]
pub fn extra_cases(lo: u32) -> &'static [u32] {
    match EXTRA_CASES.binary_search_by_key(&lo, |&(k, _)| k) {
        Ok(i) => EXTRA_CASES.get(i).map_or(&[], |&(_, v)| v),
        Err(_) => &[],
    }
}

/// The mapped character, unless it is unassigned in Unicode 15.0.0 (a letter added in 16.0 that Rust maps to and
/// Python does not know): then the character itself.
fn assigned_or(cp: u32, mapped: Option<char>) -> u32 {
    match mapped {
        Some(m) if !is_unassigned(u32::from(m)) => u32::from(m),
        _ => cp,
    }
}

/// `_sre.unicode_tolower`: the first code point of the full lower-case mapping (the simple one for every
/// character but U+0130, whose lower-case is `i` + U+0307 and whose simple lower-case is `i`). A character
/// unassigned in Unicode 15.0.0 maps to itself.
#[must_use]
pub fn simple_lower(cp: u32) -> u32 {
    match char::from_u32(cp) {
        Some(c) if !is_unassigned(cp) => assigned_or(cp, c.to_lowercase().next()),
        _ => cp,
    }
}

/// `_sre.unicode_toupper` (first code point of the full upper-case mapping).
#[must_use]
pub fn simple_upper(cp: u32) -> u32 {
    match char::from_u32(cp) {
        Some(c) if !is_unassigned(cp) => assigned_or(cp, c.to_uppercase().next()),
        _ => cp,
    }
}

/// `_sre.unicode_iscased`: the character changes under lower- or upper-casing.
#[must_use]
pub fn iscased(cp: u32) -> bool {
    simple_lower(cp) != cp || simple_upper(cp) != cp
}

/// Every code point whose `simple_upper` differs from itself, with that upper-case, sorted by code point (built
/// once on first use).
#[must_use]
pub(crate) fn uppered_points() -> &'static [(u32, u32)] {
    static CHANGED: OnceLock<Vec<(u32, u32)>> = OnceLock::new();
    CHANGED.get_or_init(|| {
        (0..=0x10FFFFu32)
            .filter_map(|cp| {
                let up = simple_upper(cp);
                (up != cp).then_some((cp, up))
            })
            .collect()
    })
}

/// Every code point whose `simple_lower` differs from itself, with that lower-case, sorted by code point
/// (about 1,400 entries; built once on first use).
#[must_use]
pub(crate) fn lowered_points() -> &'static [(u32, u32)] {
    static CHANGED: OnceLock<Vec<(u32, u32)>> = OnceLock::new();
    CHANGED.get_or_init(|| {
        (0..=0x10FFFFu32)
            .filter_map(|cp| {
                let lo = simple_lower(cp);
                (lo != cp).then_some((cp, lo))
            })
            .collect()
    })
}
