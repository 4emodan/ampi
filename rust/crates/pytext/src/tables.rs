//! Python 3.12.3's Unicode tables (Unicode 15.0.0), generated into static range lists by `build.rs` from
//! `tests/vectors/py_unicode_tables.json`.
//!
//! Rust 1.88's standard library has Unicode 16.0 and the `regex` crate has its own tables; neither is used for
//! Python semantics anywhere in this crate (design `docs/rust/stage2-bridge.md`, S5). The table names are the
//! JSON keys in upper case: `RE_W`, `RE_S`, `RE_D`, `STR_ISSPACE`, `STR_STRIP_DEFAULT`, `STR_SPLITLINES_BREAK`,
//! `STR_ISALPHA`, `STR_ISDECIMAL`, `STR_ISDIGIT`, `STR_ISNUMERIC`, `STR_ISALNUM`, `STR_ISPRINTABLE` and
//! `CATEGORY_CC`, `CATEGORY_CF`, `CATEGORY_CS`, `CATEGORY_CO`, `CATEGORY_CN`, `CATEGORY_MN`, `CATEGORY_MC`,
//! `CATEGORY_ME`, `CATEGORY_ZS`, `CATEGORY_ZL`, `CATEGORY_ZP`.

include!(concat!(env!("OUT_DIR"), "/tables.rs"));

/// Whether `cp` is inside one of the sorted, disjoint inclusive `(first, last)` ranges.
#[must_use]
pub fn contains(table: &[(u32, u32)], cp: u32) -> bool {
    table
        .binary_search_by(|&(first, last)| {
            if cp < first {
                std::cmp::Ordering::Greater
            } else if cp > last {
                std::cmp::Ordering::Less
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}
