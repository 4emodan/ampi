//! Time and randomness as the store writes them.
//!
//! Timestamps in `bridge.sqlite3` are TEXT, ISO-8601 in UTC with whole seconds and a `+00:00` offset:
//! `datetime.now(timezone.utc).isoformat(timespec="seconds")` (`2026-12-07T10:00:00+00:00`). The microseconds are
//! cut, not rounded. Time goes through a [`Clock`] so that tests can fix it.

use std::sync::{Mutex, PoisonError};

use jiff::{SignedDuration, Timestamp, tz::TimeZone};

use crate::error::StoreError;

/// Where "now" comes from.
pub trait Clock: Send + Sync {
    /// `datetime.now(timezone.utc)`.
    fn now(&self) -> Timestamp;
}

/// The system clock.
#[derive(Clone, Copy, Debug, Default)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn now(&self) -> Timestamp {
        Timestamp::now()
    }
}

/// A clock that says what it was told (tests).
#[derive(Debug)]
pub struct FixedClock(Mutex<Timestamp>);

impl FixedClock {
    /// A clock at `t`.
    #[must_use]
    pub fn new(t: Timestamp) -> Self {
        Self(Mutex::new(t))
    }

    /// Moves the clock.
    pub fn set(&self, t: Timestamp) {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner) = t;
    }
}

impl Clock for FixedClock {
    fn now(&self) -> Timestamp {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

/// `dt.isoformat(timespec="seconds")` of an aware UTC datetime.
#[must_use]
pub fn iso(t: Timestamp) -> String {
    let z = t.to_zoned(TimeZone::UTC);
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}+00:00",
        z.year(),
        z.month(),
        z.day(),
        z.hour(),
        z.minute(),
        z.second()
    )
}

/// `dt.strftime("%Y%m%d-%H%M%S-")`.
#[must_use]
pub fn run_id_prefix(t: Timestamp) -> String {
    let z = t.to_zoned(TimeZone::UTC);
    format!(
        "{:04}{:02}{:02}-{:02}{:02}{:02}-",
        z.year(),
        z.month(),
        z.day(),
        z.hour(),
        z.minute(),
        z.second()
    )
}

/// `dt.replace(hour=0, minute=0, second=0, microsecond=0)`: the start of the UTC day.
#[must_use]
pub fn start_of_day(t: Timestamp) -> Timestamp {
    let secs = t.as_second();
    Timestamp::from_second(secs - secs.rem_euclid(86_400)).unwrap_or(t)
}

/// `timedelta(minutes=m)`, rounded to a whole microsecond like Python (round half to even); `None` where it does
/// not fit.
#[must_use]
pub fn minutes(m: f64) -> Option<SignedDuration> {
    let micros = (m * 60_000_000.0).round_ties_even();
    if !micros.is_finite() || micros.abs() > 9.0e15 {
        return None;
    }
    Some(SignedDuration::from_micros(micros as i64))
}

/// `t + delta`; `None` where the result is out of range (Python raises `OverflowError`).
#[must_use]
pub fn add(t: Timestamp, delta: SignedDuration) -> Option<Timestamp> {
    t.checked_add(delta).ok()
}

/// 16 random bytes (`os.urandom(16)`).
///
/// # Errors
/// The system has no randomness.
pub fn random16() -> Result<[u8; 16], StoreError> {
    let mut buf = [0u8; 16];
    let mut got = 0;
    while got < buf.len() {
        let n = rustix::rand::getrandom(&mut buf[got..], rustix::rand::GetRandomFlags::empty())
            .map_err(|e| StoreError::Random(e.to_string()))?;
        if n == 0 {
            return Err(StoreError::Random("getrandom returned nothing".to_owned()));
        }
        got += n;
    }
    Ok(buf)
}

/// `str(uuid.uuid4())`.
///
/// # Errors
/// As [`random16`].
pub fn uuid4() -> Result<String, StoreError> {
    let mut b = random16()?;
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    let hex: String = b.iter().map(|x| format!("{x:02x}")).collect();
    Ok(format!(
        "{}-{}-{}-{}-{}",
        &hex[0..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..32]
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn iso_cuts_the_fraction() {
        let t: Timestamp = "2026-12-07T10:15:00.987654Z".parse().unwrap_or_default();
        assert_eq!(iso(t), "2026-12-07T10:15:00+00:00");
        let new_year: Timestamp = "2027-01-01T00:00:00Z".parse().unwrap_or_default();
        assert_eq!(iso(new_year), "2027-01-01T00:00:00+00:00");
        assert_eq!(run_id_prefix(t), "20261207-101500-");
        assert_eq!(iso(start_of_day(t)), "2026-12-07T00:00:00+00:00");
    }

    #[test]
    fn minutes_round_like_python() {
        assert_eq!(minutes(60.0).map(|d| d.as_secs()), Some(3600));
        assert_eq!(minutes(0.5).map(|d| d.as_secs()), Some(30));
        assert_eq!(minutes(f64::NAN), None);
    }

    #[test]
    fn uuid_shape() {
        let u = uuid4().unwrap_or_default();
        assert_eq!(u.len(), 36);
        assert_eq!(u.as_bytes().get(14), Some(&b'4'));
        assert!(matches!(
            u.as_bytes().get(19),
            Some(b'8' | b'9' | b'a' | b'b')
        ));
    }
}
