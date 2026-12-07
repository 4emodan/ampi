//! Subquadratic conversion of `0x`/`0o`/`0b` digit strings to decimal text.
//!
//! Numbers are little-endian vectors of base-10^9 limbs (no trailing zero limbs; zero is empty). The digits are cut
//! into 60-bit leaves, which are merged pairwise bottom-up with Karatsuba multiplication by 2^(60*2^j).

const BASE: u64 = 1_000_000_000;
const KARATSUBA_MIN: usize = 40;

fn trim(mut a: &[u32]) -> &[u32] {
    while let Some((&0, rest)) = a.split_last() {
        a = rest;
    }
    a
}

fn add(a: &[u32], b: &[u32]) -> Vec<u32> {
    let (long, short) = if a.len() >= b.len() { (a, b) } else { (b, a) };
    let mut out = Vec::with_capacity(long.len() + 1);
    let mut carry = 0u64;
    for (i, &x) in long.iter().enumerate() {
        let s = u64::from(x) + u64::from(short.get(i).copied().unwrap_or(0)) + carry;
        out.push((s % BASE) as u32);
        carry = s / BASE;
    }
    if carry > 0 {
        out.push(carry as u32);
    }
    out
}

/// `a -= b`, where `a >= b`.
fn sub_assign(a: &mut [u32], b: &[u32]) {
    let mut borrow = 0u64;
    for (i, x) in a.iter_mut().enumerate() {
        let sub = u64::from(b.get(i).copied().unwrap_or(0)) + borrow;
        let cur = u64::from(*x);
        if cur >= sub {
            *x = (cur - sub) as u32;
            borrow = 0;
        } else {
            *x = (cur + BASE - sub) as u32;
            borrow = 1;
        }
        if borrow == 0 && i >= b.len() {
            break;
        }
    }
}

/// `out += x * BASE^shift`; `out` must be long enough to hold the result.
fn add_shifted(out: &mut Vec<u32>, x: &[u32], shift: usize) {
    if out.len() < shift + x.len() + 1 {
        out.resize(shift + x.len() + 1, 0);
    }
    let mut carry = 0u64;
    let mut i = 0;
    while i < x.len() || carry > 0 {
        let cur = u64::from(out[shift + i]) + u64::from(x.get(i).copied().unwrap_or(0)) + carry;
        out[shift + i] = (cur % BASE) as u32;
        carry = cur / BASE;
        i += 1;
        if shift + i >= out.len() && carry > 0 {
            out.push(0);
        }
    }
}

fn school(a: &[u32], b: &[u32]) -> Vec<u32> {
    let mut res = vec![0u32; a.len() + b.len()];
    for (i, &x) in a.iter().enumerate() {
        let mut carry = 0u64;
        for (j, &y) in b.iter().enumerate() {
            let cur = u64::from(res[i + j]) + u64::from(x) * u64::from(y) + carry;
            res[i + j] = (cur % BASE) as u32;
            carry = cur / BASE;
        }
        res[i + b.len()] = carry as u32;
    }
    res
}

fn mul(a: &[u32], b: &[u32]) -> Vec<u32> {
    let (a, b) = (trim(a), trim(b));
    let (a, b) = if a.len() >= b.len() { (a, b) } else { (b, a) };
    if b.is_empty() {
        return Vec::new();
    }
    let mut res = if b.len() < KARATSUBA_MIN {
        school(a, b)
    } else if a.len() >= 2 * b.len() {
        let mut acc = vec![0u32; a.len() + b.len() + 1];
        for (k, chunk) in a.chunks(b.len()).enumerate() {
            let part = mul(chunk, b);
            add_shifted(&mut acc, &part, k * b.len());
        }
        acc
    } else {
        let m = a.len() / 2;
        let (a0, a1) = a.split_at(m);
        let (b0, b1) = b.split_at(m.min(b.len()));
        let z0 = mul(a0, b0);
        let z2 = mul(a1, b1);
        let mut z1 = mul(&add(trim(a0), a1), &add(trim(b0), b1));
        sub_assign(&mut z1, &z0);
        sub_assign(&mut z1, &z2);
        let mut acc = vec![0u32; a.len() + b.len() + 1];
        add_shifted(&mut acc, &z0, 0);
        add_shifted(&mut acc, trim(&z1), m);
        add_shifted(&mut acc, &z2, 2 * m);
        acc
    };
    while res.last() == Some(&0) {
        res.pop();
    }
    res
}

fn from_u64(mut v: u64) -> Vec<u32> {
    let mut out = Vec::new();
    while v > 0 {
        out.push((v % BASE) as u32);
        v /= BASE;
    }
    out
}

/// The decimal digits of the integer written with `radix` 2, 8 or 16 digits (no underscores, not empty).
pub(crate) fn power_of_two_to_decimal(digits: &str, radix: u32) -> String {
    let bits = radix.trailing_zeros() as usize;
    let per_leaf = 60 / bits;
    let values: Vec<u64> = digits
        .chars()
        .map(|c| u64::from(c.to_digit(radix).unwrap_or(0)))
        .collect();
    // Leaves, least significant first.
    let mut level: Vec<Vec<u32>> = values
        .rchunks(per_leaf)
        .map(|chunk| from_u64(chunk.iter().fold(0u64, |acc, &d| (acc << bits) | d)))
        .collect();
    let mut factor = from_u64(1u64 << 60);
    while level.len() > 1 {
        let next: Vec<Vec<u32>> = level
            .chunks(2)
            .map(|pair| match pair {
                [lo, hi] => {
                    let mut r = mul(hi, &factor);
                    if r.len() < lo.len() + 1 {
                        r.resize(lo.len() + 1, 0);
                    }
                    add_shifted(&mut r, lo, 0);
                    while r.last() == Some(&0) {
                        r.pop();
                    }
                    r
                }
                [only] => only.clone(),
                _ => Vec::new(),
            })
            .collect();
        level = next;
        if level.len() > 1 {
            factor = mul(&factor, &factor);
        }
    }
    let number = level.pop().unwrap_or_default();
    let number = trim(&number);
    let Some((top, rest)) = number.split_last() else {
        return "0".to_owned();
    };
    let mut out = top.to_string();
    for limb in rest.iter().rev() {
        out.push_str(&format!("{limb:09}"));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The old quadratic algorithm, kept as the reference.
    fn reference(digits: &str, radix: u32) -> String {
        let bits_per_digit = radix.trailing_zeros() as usize;
        let mut limbs: Vec<u32> = Vec::new();
        for (i, c) in digits.chars().rev().enumerate() {
            let d = c.to_digit(radix).unwrap_or(0);
            let bit = i * bits_per_digit;
            let (word, shift) = (bit / 32, bit % 32);
            if limbs.len() <= word + 1 {
                limbs.resize(word + 2, 0);
            }
            let wide = u64::from(d) << shift;
            limbs[word] |= (wide & 0xFFFF_FFFF) as u32;
            limbs[word + 1] |= (wide >> 32) as u32;
        }
        while limbs.last() == Some(&0) {
            limbs.pop();
        }
        if limbs.is_empty() {
            return "0".to_owned();
        }
        let mut chunks: Vec<u32> = Vec::new();
        while !limbs.is_empty() {
            let mut rem: u64 = 0;
            for limb in limbs.iter_mut().rev() {
                let cur = (rem << 32) | u64::from(*limb);
                *limb = (cur / 1_000_000_000) as u32;
                rem = cur % 1_000_000_000;
            }
            chunks.push(rem as u32);
            while limbs.last() == Some(&0) {
                limbs.pop();
            }
        }
        let mut out = String::new();
        for (i, chunk) in chunks.iter().rev().enumerate() {
            if i == 0 {
                out.push_str(&chunk.to_string());
            } else {
                out.push_str(&format!("{chunk:09}"));
            }
        }
        out
    }

    fn pseudo_digits(n: usize, radix: u32, seed: u64) -> String {
        let mut s = seed;
        (0..n)
            .map(|_| {
                s = s
                    .wrapping_mul(6364136223846793005)
                    .wrapping_add(1442695040888963407);
                char::from_digit(((s >> 33) % u64::from(radix)) as u32, radix).unwrap_or('0')
            })
            .collect()
    }

    #[test]
    fn matches_the_quadratic_reference() {
        for radix in [2u32, 8, 16] {
            for n in [
                1usize, 2, 14, 15, 16, 20, 21, 59, 60, 61, 120, 121, 500, 2000, 9000, 30000,
            ] {
                for seed in 0..3u64 {
                    let d = pseudo_digits(n, radix, seed + n as u64);
                    assert_eq!(
                        power_of_two_to_decimal(&d, radix),
                        reference(&d, radix),
                        "radix {radix} n {n}"
                    );
                }
            }
            let zeros = "0".repeat(300);
            assert_eq!(power_of_two_to_decimal(&zeros, radix), "0");
            let max = char::from_digit(radix - 1, radix)
                .unwrap_or('1')
                .to_string()
                .repeat(20000);
            assert_eq!(power_of_two_to_decimal(&max, radix), reference(&max, radix));
            let pow = format!("1{}", "0".repeat(20000));
            assert_eq!(power_of_two_to_decimal(&pow, radix), reference(&pow, radix));
        }
    }
}
