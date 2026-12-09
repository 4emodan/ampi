//! `re` flags, with the integer values of Python 3.12 (`re.I == 2`, `re.M == 8`, `re.S == 16`, ...).

use std::ops::BitOr;

/// A set of `re` flags.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Flags(u32);

impl Flags {
    /// No flags.
    pub const NONE: Flags = Flags(0);
    /// `re.T` (`re.TEMPLATE`), a global flag; not translated.
    pub const T: Flags = Flags(1);
    /// `re.I` (`re.IGNORECASE`).
    pub const I: Flags = Flags(2);
    /// `re.L` (`re.LOCALE`): Python refuses it for a str pattern.
    pub const L: Flags = Flags(4);
    /// `re.M` (`re.MULTILINE`).
    pub const M: Flags = Flags(8);
    /// `re.S` (`re.DOTALL`).
    pub const S: Flags = Flags(16);
    /// `re.U` (`re.UNICODE`): the default for text patterns, accepted and ignored.
    pub const U: Flags = Flags(32);
    /// `re.X` (`re.VERBOSE`).
    pub const X: Flags = Flags(64);
    /// `re.DEBUG`, a global flag that prints the parsed pattern; not translated.
    pub const DEBUG: Flags = Flags(128);
    /// `re.A` (`re.ASCII`): the classes `\w \s \d \b` and case folding see only ASCII.
    pub const A: Flags = Flags(256);

    /// The bits Python gives the flags (`re.I | re.S` is 18).
    #[must_use]
    pub fn bits(self) -> u32 {
        self.0
    }

    /// Flags from Python's integer value (not checked; [`super::PyRegex::new`] refuses what it cannot do).
    #[must_use]
    pub fn from_bits(bits: u32) -> Self {
        Flags(bits)
    }

    /// Whether every flag of `other` is set.
    #[must_use]
    pub fn contains(self, other: Flags) -> bool {
        self.0 & other.0 == other.0
    }
}

impl BitOr for Flags {
    type Output = Flags;

    fn bitor(self, rhs: Flags) -> Flags {
        Flags(self.0 | rhs.0)
    }
}
