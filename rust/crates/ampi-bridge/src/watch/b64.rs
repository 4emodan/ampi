//! Base64 as the engine uses it (`base64.b64encode`, `base64.b64decode(d)` and `b64decode(d, validate=True)`), written
//! here because the `base64` crate is only a dev-dependency of this crate (no new dependencies in 2e).

const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// `base64.b64encode(data).decode()`.
#[must_use]
pub fn encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            chunk.get(1).copied().unwrap_or(0),
            chunk.get(2).copied().unwrap_or(0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        let pick = |shift: u32| char::from(ALPHABET[((n >> shift) & 63) as usize]);
        out.push(pick(18));
        out.push(pick(12));
        out.push(if chunk.len() > 1 { pick(6) } else { '=' });
        out.push(if chunk.len() > 2 { pick(0) } else { '=' });
    }
    out
}

fn value(c: u8) -> Option<u8> {
    match c {
        b'A'..=b'Z' => Some(c - b'A'),
        b'a'..=b'z' => Some(c - b'a' + 26),
        b'0'..=b'9' => Some(c - b'0' + 52),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

/// `base64.b64decode(text)` (no `validate`): characters outside the alphabet are skipped, `=` ends the data once its
/// quad is complete (CPython 3.12's `binascii.a2b_base64`).
///
/// # Errors
/// The text of Python's `binascii.Error`.
pub fn decode(text: &str) -> Result<Vec<u8>, String> {
    decode_with(text, false)
}

/// `base64.b64decode(text, validate=True)`: a character outside the alphabet is an error.
///
/// # Errors
/// The text of Python's `binascii.Error`.
pub fn decode_strict(text: &str) -> Result<Vec<u8>, String> {
    decode_with(text, true)
}

fn decode_with(text: &str, strict: bool) -> Result<Vec<u8>, String> {
    let bytes = text.as_bytes();
    if strict {
        // `^[A-Za-z0-9+/]*={0,2}$`
        let body = bytes.iter().take_while(|c| **c != b'=').count();
        let tail = bytes.get(body..).unwrap_or_default();
        if tail.len() > 2
            || tail.iter().any(|c| *c != b'=')
            || bytes
                .get(..body)
                .is_none_or(|b| b.iter().any(|c| value(*c).is_none()))
        {
            return Err("Non-base64 digit found".to_owned());
        }
    }
    let mut out = Vec::with_capacity(bytes.len() / 4 * 3);
    let mut acc: u32 = 0;
    let mut bits = 0u32;
    let mut quad = 0usize;
    let mut pads = 0usize;
    for &c in bytes {
        if c == b'=' {
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    return Ok(out);
                }
            }
            continue;
        }
        let Some(v) = value(c) else { continue };
        pads = 0;
        acc = (acc << 6) | u32::from(v);
        bits += 6;
        quad += 1;
        if bits >= 8 {
            bits -= 8;
            out.push(((acc >> bits) & 0xff) as u8);
            acc &= (1 << bits) - 1;
        }
        if quad == 4 {
            quad = 0;
            acc = 0;
            bits = 0;
        }
    }
    if quad != 0 {
        return Err("Incorrect padding".to_owned());
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_round_trips_every_length() {
        for n in 0..40u8 {
            let data: Vec<u8> = (0..n).map(|i| i.wrapping_mul(37)).collect();
            assert_eq!(decode(&encode(&data)).unwrap(), data);
            assert_eq!(decode_strict(&encode(&data)).unwrap(), data);
        }
        assert_eq!(encode(b"hello"), "aGVsbG8=");
    }

    #[test]
    fn a_lenient_decode_drops_what_is_not_the_alphabet() {
        assert_eq!(decode("aGVs\nbG8=").unwrap(), b"hello");
        assert_eq!(decode("aGVsbG8").unwrap_err(), "Incorrect padding");
        assert!(decode_strict("aGVs bG8=").is_err());
        assert!(decode_strict("aGVsbG8===").is_err());
    }
}
