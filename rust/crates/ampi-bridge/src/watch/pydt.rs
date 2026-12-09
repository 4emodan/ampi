//! The little of Python's `datetime` and `timedelta` that `triggers._every` and `triggers._at` use, and the text
//! conversions around them (`int(text)`, `str.strftime` of three formats, `datetime.fromisoformat`).
//!
//! Python's rules that matter here (docs/rust/stage2-bridge.md 7.3 item 5):
//!
//! * A `datetime` is a wall clock (year 1..=9999, microseconds) with an optional fixed offset. Two aware datetimes
//!   that do not share a `tzinfo` object compare as instants; two that share one (everything `_at` builds from one
//!   `ZoneInfo`) compare and subtract as **wall clocks**, whatever the zone's offset was at either time. [`Naive`]
//!   is that wall clock: `_at` never converts back to an instant.
//! * `timedelta(minutes=x)` takes whole microseconds from the integer part of `x` and rounds the rest half to even
//!   ([`minutes`]).
//! * Mixing naive and aware datetimes in a comparison or subtraction is a `TypeError`.

use pyjson::{PyInt, Value};
use pytext::chars;
use watch_spec::py;

use super::PyError;

/// Microseconds in a day.
pub const US_DAY: i64 = 86_400_000_000;
/// The ordinal of 1970-01-01 (`date(1970, 1, 1).toordinal()`).
const UNIX_ORDINAL: i64 = 719_163;
/// The ordinal of 9999-12-31.
const MAX_ORDINAL: i64 = 3_652_059;
/// `timedelta.max.days`.
const MAX_DELTA_DAYS: i128 = 999_999_999;

/// `calendar.day_name`, Monday first (what `strftime("%A")` writes in the C locale).
pub const DAY_NAMES: [&str; 7] = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
];

fn is_leap(y: i64) -> bool {
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

fn days_in_month(y: i64, m: i64) -> i64 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        _ if is_leap(y) => 29,
        _ => 28,
    }
}

/// Days since 1970-01-01 of a proleptic Gregorian date.
fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// The date of a day count since 1970-01-01.
fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn date_out_of_range() -> PyError {
    PyError::overflow("date value out of range")
}

/// A wall clock: microseconds since 0001-01-01 00:00:00 (the first ordinal day starts at 0), no zone. Compares and
/// subtracts as Python does for two datetimes of one `tzinfo`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub struct Naive(i64);

impl Naive {
    /// `datetime(year, month, day, hour, minute, second, microsecond)`, with Python's checks and texts.
    ///
    /// # Errors
    /// `ValueError` for a field out of range.
    pub fn new(
        year: i128,
        month: i128,
        day: i128,
        hour: i128,
        minute: i128,
        second: i128,
        micro: i128,
    ) -> Result<Self, PyError> {
        if !(1..=9999).contains(&year) {
            return Err(PyError::value_error(format!("year {year} is out of range")));
        }
        if !(1..=12).contains(&month) {
            return Err(PyError::value_error("month must be in 1..12"));
        }
        let (y, m) = (year as i64, month as i64);
        if day < 1 || day > i128::from(days_in_month(y, m)) {
            return Err(PyError::value_error("day is out of range for month"));
        }
        if !(0..=23).contains(&hour) {
            return Err(PyError::value_error("hour must be in 0..23"));
        }
        if !(0..=59).contains(&minute) {
            return Err(PyError::value_error("minute must be in 0..59"));
        }
        if !(0..=59).contains(&second) {
            return Err(PyError::value_error("second must be in 0..59"));
        }
        if !(0..=999_999).contains(&micro) {
            return Err(PyError::value_error("microsecond must be in 0..999999"));
        }
        let ordinal = days_from_civil(y, m, day as i64) + UNIX_ORDINAL;
        let tod = ((hour * 60 + minute) * 60 + second) * 1_000_000 + micro;
        Ok(Self((ordinal - 1) * US_DAY + tod as i64))
    }

    /// The wall clock of a Unix time in microseconds (UTC, or a zone's local time after adding its offset).
    ///
    /// # Errors
    /// `OverflowError` outside year 1..=9999.
    pub fn from_unix_us(us: i64) -> Result<Self, PyError> {
        let t = us
            .checked_add((UNIX_ORDINAL - 1) * US_DAY)
            .ok_or_else(date_out_of_range)?;
        Self::checked(i128::from(t))
    }

    fn checked(t: i128) -> Result<Self, PyError> {
        if (0..i128::from(MAX_ORDINAL) * i128::from(US_DAY)).contains(&t) {
            Ok(Self(t as i64))
        } else {
            Err(date_out_of_range())
        }
    }

    /// Microseconds since the Unix epoch, read as UTC.
    #[must_use]
    pub fn unix_us(self) -> i64 {
        self.0 - (UNIX_ORDINAL - 1) * US_DAY
    }

    /// The ordinal day (`date.toordinal()`).
    #[must_use]
    pub fn ordinal(self) -> i64 {
        self.0.div_euclid(US_DAY) + 1
    }

    /// `(year, month, day)`.
    #[must_use]
    pub fn ymd(self) -> (i64, i64, i64) {
        civil_from_days(self.ordinal() - UNIX_ORDINAL)
    }

    /// `(hour, minute, second, microsecond)`.
    #[must_use]
    pub fn hmsu(self) -> (i64, i64, i64, i64) {
        let t = self.0.rem_euclid(US_DAY);
        let us = t % 1_000_000;
        let s = t / 1_000_000;
        (s / 3600, s / 60 % 60, s % 60, us)
    }

    /// `date.weekday()`: Monday is 0.
    #[must_use]
    pub fn weekday(self) -> usize {
        ((self.ordinal() + 6) % 7) as usize
    }

    /// `self + timedelta(microseconds=delta)`.
    ///
    /// # Errors
    /// `OverflowError: date value out of range`.
    pub fn add_us(self, delta: i128) -> Result<Self, PyError> {
        Self::checked(i128::from(self.0) + delta)
    }

    /// `self - timedelta(days=days)` as the date part only: the same wall clock `days` days earlier.
    ///
    /// # Errors
    /// `OverflowError: date value out of range`.
    pub fn sub_days(self, days: i64) -> Result<Self, PyError> {
        self.add_us(-i128::from(days) * i128::from(US_DAY))
    }

    /// `self - other` in microseconds.
    #[must_use]
    pub fn diff_us(self, other: Self) -> i128 {
        i128::from(self.0) - i128::from(other.0)
    }

    /// `strftime("%Y-%m-%d %H:%M")` (glibc `%Y`: no zero padding).
    #[must_use]
    pub fn key_text(self) -> String {
        let (y, m, d) = self.ymd();
        let (hh, mm, _, _) = self.hmsu();
        format!("{y}-{m:02}-{d:02} {hh:02}:{mm:02}")
    }

    /// `strftime("%A %Y-%m-%d %H:%M")`.
    #[must_use]
    pub fn slot_text(self) -> String {
        format!("{} {}", DAY_NAMES[self.weekday()], self.key_text())
    }

    fn iso_fields(self) -> String {
        let (y, m, d) = self.ymd();
        let (hh, mm, ss, _) = self.hmsu();
        format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}")
    }
}

/// An aware or naive `datetime` with a fixed offset (what `datetime.fromisoformat` and `now(timezone.utc)` make).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Dt {
    /// The wall clock.
    pub wall: Naive,
    /// The offset from UTC in microseconds; `None` for a naive datetime.
    pub offset_us: Option<i64>,
}

impl Dt {
    /// `datetime.now(timezone.utc)` of an instant.
    ///
    /// # Errors
    /// `OverflowError` outside year 1..=9999.
    pub fn utc(t: jiff::Timestamp) -> Result<Self, PyError> {
        Ok(Self {
            wall: Naive::from_unix_us(t.as_microsecond())?,
            offset_us: Some(0),
        })
    }

    /// The instant (Unix microseconds) of an aware datetime; `None` for a naive one.
    #[must_use]
    pub fn instant_us(&self) -> Option<i64> {
        Some(self.wall.unix_us() - self.offset_us?)
    }

    /// `dt.isoformat(timespec="seconds")`: microseconds dropped, not rounded; the offset as `+HH:MM` (with `:SS`
    /// and `.ffffff` where the offset has them).
    #[must_use]
    pub fn isoformat(&self) -> String {
        let mut out = self.wall.iso_fields();
        if let Some(off) = self.offset_us {
            out.push_str(&format_offset(off));
        }
        out
    }

    fn mix_error(&self, other: &Dt, what: &str) -> Option<PyError> {
        (self.offset_us.is_some() != other.offset_us.is_some()).then(|| {
            PyError::type_error(format!(
                "can't {what} offset-naive and offset-aware datetimes"
            ))
        })
    }

    /// `self - other` in microseconds (instants for aware datetimes, wall clocks for naive ones).
    ///
    /// # Errors
    /// `TypeError` for a naive and an aware datetime.
    pub fn diff_us(&self, other: &Dt) -> Result<i128, PyError> {
        if let Some(e) = self.mix_error(other, "subtract") {
            return Err(e);
        }
        Ok(match (self.instant_us(), other.instant_us()) {
            (Some(a), Some(b)) => i128::from(a) - i128::from(b),
            _ => self.wall.diff_us(other.wall),
        })
    }

    /// `self < other`.
    ///
    /// # Errors
    /// `TypeError` for a naive and an aware datetime.
    pub fn lt(&self, other: &Dt) -> Result<bool, PyError> {
        if let Some(e) = self.mix_error(other, "compare") {
            return Err(e);
        }
        Ok(self.diff_us(other)? < 0)
    }

    /// `self + timedelta(microseconds=delta)` (the offset stays).
    ///
    /// # Errors
    /// `OverflowError: date value out of range`.
    pub fn add_us(&self, delta: i128) -> Result<Dt, PyError> {
        Ok(Dt {
            wall: self.wall.add_us(delta)?,
            offset_us: self.offset_us,
        })
    }

    /// `datetime.fromisoformat(text)` (Python 3.12: most ISO 8601 forms). The strings the bridge writes
    /// (`isoformat(timespec="seconds")`) and the usual variants parse; the text of a failure is Python's
    /// `Invalid isoformat string: '...'`.
    ///
    /// # Errors
    /// `ValueError`.
    pub fn from_isoformat(s: &str) -> Result<Dt, PyError> {
        let bad = || PyError::value_error(format!("Invalid isoformat string: {}", py::repr(s)));
        parse_iso(s).map_err(|e| e.unwrap_or_else(bad))
    }
}

fn format_offset(off: i64) -> String {
    let sign = if off < 0 { '-' } else { '+' };
    let a = off.unsigned_abs();
    let (h, m, s, us) = (
        a / 3_600_000_000,
        a / 60_000_000 % 60,
        a / 1_000_000 % 60,
        a % 1_000_000,
    );
    let mut out = format!("{sign}{h:02}:{m:02}");
    if s != 0 || us != 0 {
        out.push_str(&format!(":{s:02}"));
    }
    if us != 0 {
        out.push_str(&format!(".{us:06}"));
    }
    out
}

/// Reads exactly `n` ASCII digits at `i` (`parse_digits`).
fn digits(b: &[u8], i: usize, n: usize) -> Option<(i128, usize)> {
    let part = b.get(i..i + n)?;
    if !part.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let v = part
        .iter()
        .fold(0i128, |acc, d| acc * 10 + i128::from(d - b'0'));
    Some((v, i + n))
}

/// `_find_isoformat_datetime_separator`.
fn separator_location(b: &[u8]) -> usize {
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    if b.len() == 7 {
        return 7;
    }
    if at(4) == b'-' {
        if at(5) == b'W' {
            if b.len() > 8 && at(8) == b'-' { 10 } else { 8 }
        } else {
            10
        }
    } else if at(4) == b'W' {
        let mut idx = 7;
        while idx < b.len() && b[idx].is_ascii_digit() {
            idx += 1;
        }
        if idx < 9 {
            idx
        } else if idx % 2 == 0 {
            7
        } else {
            8
        }
    } else {
        8
    }
}

/// `iso_to_ymd`.
fn iso_to_ymd(year: i128, week: i128, day: i128) -> Option<(i128, i128, i128)> {
    if !(1..=9999).contains(&year) {
        return None;
    }
    let y = year as i64;
    let first = days_from_civil(y, 1, 1) + UNIX_ORDINAL;
    let first_weekday = (first + 6) % 7;
    if !(1..=52).contains(&week) {
        let long_year = first_weekday == 3 || (first_weekday == 2 && is_leap(y));
        if !(week == 53 && long_year) {
            return None;
        }
    }
    if !(1..=7).contains(&day) {
        return None;
    }
    let mut week1_monday = first - first_weekday;
    if first_weekday > 3 {
        week1_monday += 7;
    }
    let ord = week1_monday + ((week as i64) - 1) * 7 + (day as i64) - 1;
    let (yy, mm, dd) = civil_from_days(ord - UNIX_ORDINAL);
    Some((i128::from(yy), i128::from(mm), i128::from(dd)))
}

/// `parse_hh_mm_ss_ff`: `Some((fields, trailing))` where `trailing` is "the text goes on after the last digit".
/// `b` ends in an implicit NUL, as the C string does.
fn hh_mm_ss_ff(b: &[u8], start: usize, end: usize) -> Option<([i128; 4], bool)> {
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    let mut vals = [0i128; 3];
    let mut p = start;
    let mut has_sep = true;
    for i in 0..3 {
        let (v, np) = digits(b, p, 2)?;
        vals[i] = v;
        p = np;
        let c = at(p);
        p += 1;
        if i == 0 {
            has_sep = c == b':';
        }
        if p >= end {
            return Some(([vals[0], vals[1], vals[2], 0], c != 0));
        } else if has_sep && c == b':' {
            continue;
        } else if c == b'.' || c == b',' {
            break;
        } else if !has_sep {
            p -= 1;
        } else {
            return None;
        }
    }
    let remains = end.saturating_sub(p);
    let to_parse = remains.min(6);
    if to_parse == 0 {
        return None;
    }
    let (mut us, mut np) = digits(b, p, to_parse)?;
    if to_parse < 6 {
        us *= [100_000i128, 10_000, 1000, 100, 10][to_parse - 1];
    }
    while at(np).is_ascii_digit() {
        np += 1;
    }
    Some(([vals[0], vals[1], vals[2], us], at(np) != 0))
}

/// The work of `datetime_fromisoformat`; `Err(None)` is "invalid isoformat string".
fn parse_iso(s: &str) -> Result<Dt, Option<PyError>> {
    let b = s.as_bytes();
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    if b.len() < 7 {
        return Err(None);
    }
    let sep = separator_location(b);
    // the date
    let (year, mut p) = digits(b, 0, 4).ok_or(None::<PyError>)?;
    let uses_sep = at(p) == b'-';
    if uses_sep {
        p += 1;
    }
    let (y, mo, d);
    if at(p) == b'W' {
        p += 1;
        let (week, np) = digits(b, p, 2).ok_or(None::<PyError>)?;
        p = np;
        let day = if p < sep {
            if uses_sep {
                if at(p) != b'-' {
                    return Err(None);
                }
                p += 1;
            }
            digits(b, p, 1).ok_or(None::<PyError>)?.0
        } else {
            1
        };
        let (yy, mm, dd) = iso_to_ymd(year, week, day).ok_or(None::<PyError>)?;
        (y, mo, d) = (yy, mm, dd);
    } else {
        let (month, np) = digits(b, p, 2).ok_or(None::<PyError>)?;
        p = np;
        if uses_sep {
            if at(p) != b'-' {
                return Err(None);
            }
            p += 1;
        }
        let (day, _) = digits(b, p, 2).ok_or(None::<PyError>)?;
        (y, mo, d) = (year, month, day);
    }
    let (mut hh, mut mi, mut ss, mut us) = (0, 0, 0, 0);
    let mut offset: Option<i64> = None;
    if b.len() > sep {
        // skip the separator character (any one character)
        let first = at(sep);
        let width = if first & 0x80 == 0 {
            1
        } else {
            match first & 0xf0 {
                0xe0 => 3,
                0xf0 => 4,
                _ => 2,
            }
        };
        let t0 = sep + width;
        if t0 > b.len() {
            return Err(None);
        }
        // where the zone starts: the first 'Z', '+' or '-' (the C loop always looks at the first character)
        let mut tz = t0;
        while tz < b.len() && !matches!(b[tz], b'Z' | b'+' | b'-') {
            tz += 1;
        }
        let (f, trailing) = hh_mm_ss_ff(b, t0, tz).ok_or(None::<PyError>)?;
        [hh, mi, ss, us] = f;
        if tz == b.len() {
            if trailing {
                return Err(None);
            }
        } else if at(tz) == b'Z' {
            if tz + 1 != b.len() {
                return Err(None);
            }
            offset = Some(0);
        } else {
            let sign: i64 = if at(tz) == b'-' { -1 } else { 1 };
            let (g, _) = hh_mm_ss_ff(b, tz + 1, b.len()).ok_or(None::<PyError>)?;
            let secs = (g[0] * 3600 + g[1] * 60 + g[2]) as i64;
            let off = sign * (secs * 1_000_000 + g[3] as i64);
            if off.abs() >= US_DAY {
                return Err(Some(PyError::value_error(
                    "offset must be a timedelta strictly between -timedelta(hours=24) and timedelta(hours=24).",
                )));
            }
            offset = Some(off);
        }
    }
    let wall = Naive::new(y, mo, d, hh, mi, ss, us).map_err(Some)?;
    Ok(Dt {
        wall,
        offset_us: offset,
    })
}

// ------------------------------------------------------------------------------------------ timedelta(minutes=)

/// `str(days)` of the floor division of `x` (a non-negative decimal integer) by `d`, as digits.
fn decimal_div(x: &str, d: u32) -> String {
    let mut out = String::new();
    let mut rem: u64 = 0;
    for c in x.bytes() {
        rem = rem * 10 + u64::from(c - b'0');
        let q = rem / u64::from(d);
        rem %= u64::from(d);
        if !(out.is_empty() && q == 0) {
            out.push(char::from(b'0' + q as u8));
        }
    }
    if out.is_empty() {
        out.push('0');
    }
    out
}

fn delta_overflow(days: &str) -> PyError {
    PyError::overflow(format!("days={days}; must have magnitude <= 999999999"))
}

/// Python's `timedelta` limit: `days` (the floor of `us / 86_400e6`) within +-999999999.
///
/// # Errors
/// `OverflowError: days=N; must have magnitude <= 999999999`.
pub fn check_delta(us: i128) -> Result<i128, PyError> {
    let days = us.div_euclid(i128::from(US_DAY));
    if days.abs() > MAX_DELTA_DAYS {
        return Err(delta_overflow(&days.to_string()));
    }
    Ok(us)
}

/// `timedelta(minutes=v)` in microseconds, by CPython's `delta_new` / `accum`: an int is exact, a float's integer
/// part is exact and its fraction is multiplied as a double and the rest rounded half to even.
///
/// # Errors
/// `TypeError` for anything but an int, bool or float; `ValueError` for NaN; `OverflowError` for infinity or a
/// delta beyond 999999999 days.
pub fn minutes(v: &Value) -> Result<i128, PyError> {
    const PER_MINUTE: i128 = 60_000_000;
    let int_us = |n: &PyInt| -> Result<i128, PyError> {
        match n.to_i64() {
            Some(m) => check_delta(i128::from(m) * PER_MINUTE),
            None => {
                // |n| > 9.2e18 minutes: far beyond the limit; the days are n * 60e6 / 86400e6 = n / 1440
                let days = decimal_div(n.digits(), 1440);
                Err(delta_overflow(&format!(
                    "{}{days}",
                    if n.is_negative() { "-" } else { "" }
                )))
            }
        }
    };
    match v {
        Value::Bool(b) => check_delta(i128::from(*b) * PER_MINUTE),
        Value::Int(n) => int_us(n),
        Value::Float(f) => {
            if f.is_nan() {
                return Err(PyError::value_error("cannot convert float NaN to integer"));
            }
            if f.is_infinite() {
                return Err(PyError::overflow(
                    "cannot convert float infinity to integer",
                ));
            }
            let ip = f.trunc();
            let frac = f - ip;
            if ip.abs() >= 1e30 {
                let digits = format!("{:.0}", ip.abs());
                let days = decimal_div(&digits, 1440);
                return Err(delta_overflow(&format!(
                    "{}{days}",
                    if ip < 0.0 { "-" } else { "" }
                )));
            }
            let mut x = (ip as i128) * PER_MINUTE;
            let mut leftover = 0.0f64;
            if frac != 0.0 {
                let d = PER_MINUTE as f64 * frac;
                let ip2 = d.trunc();
                leftover += d - ip2;
                x += ip2 as i128;
            }
            if leftover != 0.0 {
                let mut whole = leftover.round();
                if (whole - leftover).abs() == 0.5 {
                    let odd = (x & 1) as f64;
                    whole = 2.0 * ((leftover + odd) * 0.5).round() - odd;
                }
                x += whole as i128;
            }
            check_delta(x)
        }
        other => Err(PyError::type_error(format!(
            "unsupported type for timedelta minutes component: {}",
            other.type_name()
        ))),
    }
}

/// `int(delta_a / delta_b)` for two timedeltas in microseconds: the true quotient is a correctly rounded double
/// (Python divides the integers exactly), and `int()` cuts it toward zero.
///
/// # Errors
/// `ZeroDivisionError: division by zero`.
pub fn ratio_trunc(a: i128, b: i128) -> Result<i128, PyError> {
    if b == 0 {
        return Err(PyError::new("ZeroDivisionError", "division by zero"));
    }
    let neg = (a < 0) != (b < 0);
    let (n, d) = (a.unsigned_abs(), b.unsigned_abs());
    let q = n / d;
    let r = n % d;
    let bits = 128 - q.leading_zeros();
    let t = if bits >= 53 {
        // the double is a multiple of u = 2^(bits-53); round q + r/d to one, ties to even
        let u: u128 = 1 << (bits - 53);
        let low = q % u;
        let base = q - low;
        let twice = low * d * 2 + r * 2;
        let up = twice > u * d || (twice == u * d && (base / u) % 2 == 1);
        if up { base + u } else { base }
    } else {
        // below 2^53 the double keeps 2^(bits-53) resolution: q + r/d rounds up to q + 1 when it is within half a
        // step of it (an exact tie goes to the even mantissa, which is q + 1 here)
        let shift = 54 - bits;
        match (d - r).checked_mul(1u128 << shift) {
            Some(c) if r != 0 && c <= d => q + 1,
            _ => q,
        }
    };
    Ok(if neg { -(t as i128) } else { t as i128 })
}

// ------------------------------------------------------------------------------------------------ int(text)

/// `int(s)` of a str: surrounding whitespace, a sign, decimal digits of any script, single underscores between
/// digits.
///
/// # Errors
/// `ValueError: invalid literal for int() with base 10: ...`.
pub fn int_of_str(s: &str) -> Result<PyInt, PyError> {
    let bad = || {
        PyError::value_error(format!(
            "invalid literal for int() with base 10: {}",
            py::repr(s)
        ))
    };
    let trimmed = s.trim_matches(chars::isspace_char);
    let (neg, body) = match trimmed.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, trimmed.strip_prefix('+').unwrap_or(trimmed)),
    };
    let mut digits = String::new();
    let mut prev_underscore = true; // a leading underscore is not allowed
    for c in body.chars() {
        if c == '_' {
            if prev_underscore {
                return Err(bad());
            }
            prev_underscore = true;
            continue;
        }
        let v = py::decimal_value(c).ok_or_else(bad)?;
        digits.push(char::from(b'0' + v as u8));
        prev_underscore = false;
    }
    if digits.is_empty() || prev_underscore {
        return Err(bad());
    }
    let stripped = digits.trim_start_matches('0');
    let text = if stripped.is_empty() { "0" } else { stripped };
    let signed = if neg && text != "0" {
        format!("-{text}")
    } else {
        text.to_owned()
    };
    PyInt::from_decimal(&signed).ok_or_else(bad)
}

/// `int(v)` of a JSON value (the `device.notification` memory): an int or bool as it is, a float truncated, a str
/// parsed.
///
/// # Errors
/// `ValueError` (NaN, bad text), `OverflowError` (infinity), `TypeError` (none, list, dict ...).
pub fn int_of_value(v: &Value) -> Result<PyInt, PyError> {
    match v {
        Value::Bool(b) => Ok(PyInt::from_i64(i64::from(*b))),
        Value::Int(n) => Ok(n.clone()),
        Value::Float(f) => {
            if f.is_nan() {
                Err(PyError::value_error("cannot convert float NaN to integer"))
            } else if f.is_infinite() {
                Err(PyError::overflow(
                    "cannot convert float infinity to integer",
                ))
            } else {
                let t = f.trunc();
                let text = if t == 0.0 {
                    "0".to_owned()
                } else {
                    format!("{t:.0}")
                };
                PyInt::from_decimal(&text).ok_or_else(|| PyError::value_error("bad float"))
            }
        }
        Value::Str(s) => int_of_str(&s.to_string_lossy()),
        other => Err(PyError::type_error(format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{}'",
            other.type_name()
        ))),
    }
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used)]
    use super::*;

    #[test]
    fn civil_round_trip() {
        for (y, m, d) in [
            (1, 1, 1),
            (1970, 1, 1),
            (2000, 2, 29),
            (2026, 12, 8),
            (9999, 12, 31),
        ] {
            let n = Naive::new(y, m, d, 0, 0, 0, 0).unwrap();
            assert_eq!(n.ymd(), (y as i64, m as i64, d as i64));
        }
        assert_eq!(Naive::new(2026, 12, 7, 0, 0, 0, 0).unwrap().weekday(), 0);
        assert_eq!(Naive::new(1, 1, 1, 0, 0, 0, 0).unwrap().ordinal(), 1);
        assert_eq!(
            Naive::new(9999, 12, 31, 0, 0, 0, 0).unwrap().ordinal(),
            MAX_ORDINAL
        );
    }

    #[test]
    fn iso_round_trip() {
        let d = Dt::from_isoformat("2026-12-08T10:00:07.999999+02:00").unwrap();
        assert_eq!(d.isoformat(), "2026-12-08T10:00:07+02:00");
        assert!(
            Dt::from_isoformat("2026-12-08T09:50:00Z")
                .unwrap()
                .offset_us
                == Some(0)
        );
        assert!(
            Dt::from_isoformat("2026-12-08")
                .unwrap()
                .offset_us
                .is_none()
        );
        assert!(Dt::from_isoformat("soon").is_err());
        assert!(Dt::from_isoformat("").is_err());
    }

    #[test]
    fn int_text() {
        assert_eq!(int_of_str(" 0_8 ").unwrap().to_string(), "8");
        assert_eq!(int_of_str("\u{663}").unwrap().to_string(), "3");
        assert!(int_of_str("8_").is_err());
        assert!(int_of_str("").is_err());
        assert_eq!(int_of_str("-0").unwrap().to_string(), "0");
    }

    #[test]
    fn ratios_cut_toward_zero_after_rounding() {
        assert_eq!(ratio_trunc(18_000_000, 6_000_000).unwrap(), 3);
        assert_eq!(ratio_trunc(59_999_999, 20_000_000).unwrap(), 2);
        assert_eq!(ratio_trunc(-60, 20).unwrap(), -3);
        assert!(ratio_trunc(1, 0).is_err());
    }
}
