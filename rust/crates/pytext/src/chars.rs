//! Per-character predicates with Python 3.12.3 semantics, from the generated tables (never from `char::is_*`).
//!
//! Every function takes a code point as `u32` (so a code point that a Rust `char` cannot hold, a surrogate,
//! still has an answer, as in Python) and has a `char` twin where that is handier.

use crate::tables as t;

macro_rules! predicate {
    ($(#[$doc:meta])* $name:ident, $name_char:ident, $table:ident) => {
        $(#[$doc])*
        #[must_use]
        pub fn $name(cp: u32) -> bool {
            t::contains(t::$table, cp)
        }
        #[doc = concat!("`char` form of [`", stringify!($name), "`].")]
        #[must_use]
        pub fn $name_char(c: char) -> bool {
            $name(u32::from(c))
        }
    };
}

predicate!(
    /// `re` `\w` on a str pattern: Python's `Py_UNICODE_ISALNUM` or `_` (letters and every numeric category
    /// including No and Nl; combining marks are not in it). `unicodedata`-generated, `RE_W`.
    re_word, re_word_char, RE_W
);
predicate!(
    /// `re` `\s` on a str pattern (`Py_UNICODE_ISSPACE`; includes U+001C..U+001F).
    re_space, re_space_char, RE_S
);
predicate!(
    /// `re` `\d` on a str pattern: Unicode category Nd.
    re_digit, re_digit_char, RE_D
);
predicate!(
    /// `str.isspace()` of a one-character string.
    isspace, isspace_char, STR_ISSPACE
);
predicate!(
    /// What `str.strip()` with no argument removes.
    is_strip_space, is_strip_space_char, STR_STRIP_DEFAULT
);
predicate!(
    /// Characters that end a line for `str.splitlines()` (`\r\n` counts as one break, see `strs::splitlines`).
    is_line_break, is_line_break_char, STR_SPLITLINES_BREAK
);
predicate!(
    /// `str.isalpha()` of a one-character string.
    isalpha, isalpha_char, STR_ISALPHA
);
predicate!(
    /// `str.isdecimal()` of a one-character string.
    isdecimal, isdecimal_char, STR_ISDECIMAL
);
predicate!(
    /// `str.isdigit()` of a one-character string.
    isdigit, isdigit_char, STR_ISDIGIT
);
predicate!(
    /// `str.isnumeric()` of a one-character string.
    isnumeric, isnumeric_char, STR_ISNUMERIC
);
predicate!(
    /// `str.isalnum()` of a one-character string.
    isalnum, isalnum_char, STR_ISALNUM
);
predicate!(
    /// `str.isprintable()` of a one-character string.
    isprintable, isprintable_char, STR_ISPRINTABLE
);

/// The general categories the tables carry. Everything else is [`Category::Other`] (letters, numbers,
/// punctuation, symbols and the other separators), which no consumer needs to tell apart.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Category {
    /// Control.
    Cc,
    /// Format.
    Cf,
    /// Surrogate.
    Cs,
    /// Private use.
    Co,
    /// Unassigned (in Unicode 15.0.0; Rust's own tables are newer).
    Cn,
    /// Nonspacing mark.
    Mn,
    /// Spacing mark.
    Mc,
    /// Enclosing mark.
    Me,
    /// Space separator.
    Zs,
    /// Line separator.
    Zl,
    /// Paragraph separator.
    Zp,
    /// Any other category.
    Other,
}

/// `unicodedata.category(chr(cp))`, for the categories of [`Category`]. A `cp` above U+10FFFF is `Other`.
#[must_use]
pub fn category(cp: u32) -> Category {
    let tables: [(&[(u32, u32)], Category); 11] = [
        (t::CATEGORY_CC, Category::Cc),
        (t::CATEGORY_CF, Category::Cf),
        (t::CATEGORY_CS, Category::Cs),
        (t::CATEGORY_CO, Category::Co),
        (t::CATEGORY_CN, Category::Cn),
        (t::CATEGORY_MN, Category::Mn),
        (t::CATEGORY_MC, Category::Mc),
        (t::CATEGORY_ME, Category::Me),
        (t::CATEGORY_ZS, Category::Zs),
        (t::CATEGORY_ZL, Category::Zl),
        (t::CATEGORY_ZP, Category::Zp),
    ];
    if cp > 0x10FFFF {
        return Category::Other;
    }
    for (table, cat) in tables {
        if t::contains(table, cp) {
            return cat;
        }
    }
    Category::Other
}

/// Unassigned in Python 3.12.3's Unicode 15.0.0.
#[must_use]
pub fn is_unassigned(cp: u32) -> bool {
    t::contains(t::CATEGORY_CN, cp)
}

/// The test `permissions.visible` applies (`src/assistant_bridge/permissions.py:54`): category Cc, Cf, Co, Cn,
/// Zl or Zp, or a variation selector U+FE00..U+FE0F. `\n` and `\t` are the caller's business.
#[must_use]
pub fn is_hidden_for_display(cp: u32) -> bool {
    matches!(
        category(cp),
        Category::Cc | Category::Cf | Category::Co | Category::Cn | Category::Zl | Category::Zp
    ) || (0xFE00..=0xFE0F).contains(&cp)
}
