//! Sets of code points as sorted, disjoint, non-touching inclusive ranges.

use crate::tables;

/// The highest code point.
pub const MAX_CP: u32 = 0x10FFFF;

/// A set of code points (surrogates allowed here; they are dropped when a class is written for a Rust regex).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CharClass {
    ranges: Vec<(u32, u32)>,
}

impl CharClass {
    /// The empty set.
    #[must_use]
    pub fn empty() -> Self {
        Self::default()
    }

    /// A set from any ranges (unsorted, overlapping or touching ranges are normalised).
    pub fn from_ranges(iter: impl IntoIterator<Item = (u32, u32)>) -> Self {
        let mut v: Vec<(u32, u32)> = iter.into_iter().filter(|&(a, b)| a <= b).collect();
        v.sort_unstable();
        let mut out: Vec<(u32, u32)> = Vec::with_capacity(v.len());
        for (a, b) in v {
            match out.last_mut() {
                Some(last) if a <= last.1.saturating_add(1) => last.1 = last.1.max(b),
                _ => out.push((a, b)),
            }
        }
        Self { ranges: out }
    }

    /// One code point.
    #[must_use]
    pub fn single(cp: u32) -> Self {
        Self {
            ranges: vec![(cp, cp)],
        }
    }

    /// A generated table (already normalised).
    #[must_use]
    pub fn from_table(table: &[(u32, u32)]) -> Self {
        Self {
            ranges: table.to_vec(),
        }
    }

    /// The ranges, sorted and disjoint.
    #[must_use]
    pub fn ranges(&self) -> &[(u32, u32)] {
        &self.ranges
    }

    /// No code point at all.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.ranges.is_empty()
    }

    /// Membership.
    #[must_use]
    pub fn contains(&self, cp: u32) -> bool {
        tables::contains(&self.ranges, cp)
    }

    /// The union of two sets.
    #[must_use]
    pub fn union(&self, other: &Self) -> Self {
        Self::from_ranges(self.ranges.iter().chain(other.ranges.iter()).copied())
    }

    /// Everything in `0..=U+10FFFF` that is not in the set.
    #[must_use]
    pub fn complement(&self) -> Self {
        let mut out = Vec::with_capacity(self.ranges.len() + 1);
        let mut next = 0u32;
        for &(a, b) in &self.ranges {
            if a > next {
                out.push((next, a - 1));
            }
            next = b.saturating_add(1);
        }
        if next <= MAX_CP {
            out.push((next, MAX_CP));
        }
        Self { ranges: out }
    }

    /// The code points of `self` that are not in `other`.
    #[must_use]
    pub fn subtract(&self, other: &Self) -> Self {
        self.intersect(&other.complement())
    }

    /// The code points in both sets.
    #[must_use]
    pub fn intersect(&self, other: &Self) -> Self {
        let (mut i, mut j) = (0, 0);
        let mut out = Vec::new();
        while let (Some(&(a1, b1)), Some(&(a2, b2))) = (self.ranges.get(i), other.ranges.get(j)) {
            let lo = a1.max(a2);
            let hi = b1.min(b2);
            if lo <= hi {
                out.push((lo, hi));
            }
            if b1 < b2 {
                i += 1;
            } else {
                j += 1;
            }
        }
        Self { ranges: out }
    }

    /// The set without the surrogate code points (a Rust string cannot hold them).
    #[must_use]
    pub fn without_surrogates(&self) -> Self {
        self.subtract(&Self {
            ranges: vec![(0xD800, 0xDFFF)],
        })
    }
}
