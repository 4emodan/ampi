//! The date, time and datetime objects of `_re.py` (`match_to_datetime`, `match_to_localtime`) and the regular
//! expressions `RE_DATETIME` and `RE_LOCALTIME` written as matchers (they use ASCII classes only, so a hand
//! written scan with the same greedy choices matches exactly what `re` matches).

use std::fmt;

/// `datetime.date`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Date {
    /// 1..=9999.
    pub year: u16,
    /// 1..=12.
    pub month: u8,
    /// 1..=31 (valid for the month).
    pub day: u8,
}

/// `datetime.time`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Time {
    /// 0..=23.
    pub hour: u8,
    /// 0..=59.
    pub minute: u8,
    /// 0..=59.
    pub second: u8,
    /// The first six fractional digits (padded with zeros): 0..=999999.
    pub microsecond: u32,
}

/// A TOML date, time or datetime, as the `datetime` object `tomllib` returns for it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Datetime {
    /// `datetime.date`: `1979-05-27`.
    Date(Date),
    /// `datetime.time`: `07:32:00.5`.
    Time(Time),
    /// A naive `datetime.datetime`: `1979-05-27T07:32:00`.
    Local(Date, Time),
    /// An aware `datetime.datetime` with a fixed offset in minutes (`Z` is 0, as `timezone.utc`; `-00:00` too).
    Offset(Date, Time, i16),
}

impl Date {
    fn isoformat(self) -> String {
        format!("{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }
}

impl Time {
    fn isoformat(self) -> String {
        let mut s = format!("{:02}:{:02}:{:02}", self.hour, self.minute, self.second);
        if self.microsecond != 0 {
            s.push_str(&format!(".{:06}", self.microsecond));
        }
        s
    }
}

fn offset_text(minutes: i16) -> String {
    let sign = if minutes < 0 { '-' } else { '+' };
    let m = minutes.unsigned_abs();
    format!("{sign}{:02}:{:02}", m / 60, m % 60)
}

impl Datetime {
    /// `repr(obj)`: `datetime.date(1979, 5, 27)`, `datetime.time(7, 32)`,
    /// `datetime.datetime(1979, 5, 27, 7, 32, tzinfo=datetime.timezone.utc)`.
    #[must_use]
    pub fn py_repr(&self) -> String {
        fn time_args(t: &Time) -> String {
            let mut s = format!("{}, {}", t.hour, t.minute);
            if t.microsecond != 0 {
                s.push_str(&format!(", {}, {}", t.second, t.microsecond));
            } else if t.second != 0 {
                s.push_str(&format!(", {}", t.second));
            }
            s
        }
        fn date_args(d: &Date) -> String {
            format!("{}, {}, {}", d.year, d.month, d.day)
        }
        match self {
            Datetime::Date(d) => format!("datetime.date({})", date_args(d)),
            Datetime::Time(t) => format!("datetime.time({})", time_args(t)),
            Datetime::Local(d, t) => {
                format!("datetime.datetime({}, {})", date_args(d), time_args(t))
            }
            Datetime::Offset(d, t, off) => {
                let tz = if *off == 0 {
                    "datetime.timezone.utc".to_owned()
                } else {
                    let secs = i32::from(*off) * 60;
                    let (days, rest) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
                    let mut parts = Vec::new();
                    if days != 0 {
                        parts.push(format!("days={days}"));
                    }
                    if rest != 0 {
                        parts.push(format!("seconds={rest}"));
                    }
                    format!(
                        "datetime.timezone(datetime.timedelta({}))",
                        parts.join(", ")
                    )
                };
                format!(
                    "datetime.datetime({}, {}, tzinfo={tz})",
                    date_args(d),
                    time_args(t)
                )
            }
        }
    }

    /// `type(obj).__name__`: `date`, `time` or `datetime`.
    #[must_use]
    pub fn type_name(&self) -> &'static str {
        match self {
            Datetime::Date(_) => "date",
            Datetime::Time(_) => "time",
            Datetime::Local(..) | Datetime::Offset(..) => "datetime",
        }
    }

    /// `obj.isoformat()` of the Python object (`+00:00` for a zero offset, six fractional digits or none).
    #[must_use]
    pub fn isoformat(&self) -> String {
        match self {
            Datetime::Date(d) => d.isoformat(),
            Datetime::Time(t) => t.isoformat(),
            Datetime::Local(d, t) => format!("{}T{}", d.isoformat(), t.isoformat()),
            Datetime::Offset(d, t, off) => {
                format!("{}T{}{}", d.isoformat(), t.isoformat(), offset_text(*off))
            }
        }
    }
}

impl fmt::Display for Datetime {
    /// The TOML text of the value as `watch-spec` has always shown it: `T` between date and time, `Z` for a zero
    /// offset, the fraction without trailing zeros.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        fn time_text(t: &Time) -> String {
            let mut s = format!("{:02}:{:02}:{:02}", t.hour, t.minute, t.second);
            if t.microsecond != 0 {
                let frac = format!("{:06}", t.microsecond);
                s.push('.');
                s.push_str(frac.trim_end_matches('0'));
            }
            s
        }
        match self {
            Datetime::Date(d) => f.write_str(&d.isoformat()),
            Datetime::Time(t) => f.write_str(&time_text(t)),
            Datetime::Local(d, t) => write!(f, "{}T{}", d.isoformat(), time_text(t)),
            Datetime::Offset(d, t, 0) => write!(f, "{}T{}Z", d.isoformat(), time_text(t)),
            Datetime::Offset(d, t, off) => {
                write!(f, "{}T{}{}", d.isoformat(), time_text(t), offset_text(*off))
            }
        }
    }
}

fn digit(src: &[char], pos: usize) -> Option<u32> {
    // `char::to_digit` knows ASCII digits only, like `[0-9]`
    src.get(pos).and_then(|c| c.to_digit(10))
}

fn two(src: &[char], pos: usize) -> Option<u32> {
    Some(digit(src, pos)? * 10 + digit(src, pos + 1)?)
}

/// `([01][0-9]|2[0-3])` at `pos`.
fn hour_at(src: &[char], pos: usize) -> Option<u32> {
    two(src, pos).filter(|h| *h <= 23)
}

/// `([0-5][0-9])` at `pos`.
fn sixty_at(src: &[char], pos: usize) -> Option<u32> {
    two(src, pos).filter(|m| *m <= 59)
}

/// `_TIME_RE_STR` at `pos`: the time and the position after it.
fn time_at(src: &[char], pos: usize) -> Option<(Time, usize)> {
    let hour = hour_at(src, pos)?;
    if src.get(pos + 2) != Some(&':') {
        return None;
    }
    let minute = sixty_at(src, pos + 3)?;
    if src.get(pos + 5) != Some(&':') {
        return None;
    }
    let second = sixty_at(src, pos + 6)?;
    let mut end = pos + 8;
    let mut micros = 0u32;
    if src.get(end) == Some(&'.') && digit(src, end + 1).is_some() {
        let mut p = end + 1;
        let mut n = 0u32;
        while let Some(d) = digit(src, p) {
            if n < 6 {
                micros = micros * 10 + d;
                n += 1;
            }
            p += 1;
        }
        while n < 6 {
            micros *= 10;
            n += 1;
        }
        end = p;
    }
    Some((
        Time {
            hour: u8::try_from(hour).ok()?,
            minute: u8::try_from(minute).ok()?,
            second: u8::try_from(second).ok()?,
            microsecond: micros,
        },
        end,
    ))
}

/// `RE_LOCALTIME.match(src, pos)`: the time and the position after it.
pub(crate) fn match_localtime(src: &[char], pos: usize) -> Option<(Datetime, usize)> {
    let (t, end) = time_at(src, pos)?;
    Some((Datetime::Time(t), end))
}

/// The optional offset group of `RE_DATETIME`: minutes east of UTC and the position after it.
fn offset_at(src: &[char], pos: usize) -> Option<(i16, usize)> {
    match src.get(pos)? {
        'Z' | 'z' => Some((0, pos + 1)),
        sign @ ('+' | '-') => {
            let h = hour_at(src, pos + 1)?;
            if src.get(pos + 3) != Some(&':') {
                return None;
            }
            let m = sixty_at(src, pos + 4)?;
            let total = i16::try_from(h * 60 + m).ok()?;
            Some((if *sign == '-' { -total } else { total }, pos + 6))
        }
        _ => None,
    }
}

/// What `RE_DATETIME` matched, before `match_to_datetime` checks the date.
pub(crate) struct DatetimeMatch {
    /// The position after the match.
    pub end: usize,
    year: u32,
    month: u32,
    day: u32,
    time: Option<(Time, Option<i16>)>,
}

/// `RE_DATETIME.match(src, pos)`.
pub(crate) fn match_datetime(src: &[char], pos: usize) -> Option<DatetimeMatch> {
    let mut year = 0;
    for i in 0..4 {
        year = year * 10 + digit(src, pos + i)?;
    }
    if src.get(pos + 4) != Some(&'-') {
        return None;
    }
    let month = two(src, pos + 5).filter(|m| (1..=12).contains(m))?;
    if src.get(pos + 7) != Some(&'-') {
        return None;
    }
    let day = two(src, pos + 8).filter(|d| (1..=31).contains(d))?;
    let mut end = pos + 10;
    let mut time = None;
    if matches!(src.get(end), Some('T' | 't' | ' '))
        && let Some((t, after)) = time_at(src, end + 1)
    {
        end = after;
        let offset = offset_at(src, end);
        if let Some((minutes, after)) = offset {
            end = after;
            time = Some((t, Some(minutes)));
        } else {
            time = Some((t, None));
        }
    }
    Some(DatetimeMatch {
        end,
        year,
        month,
        day,
        time,
    })
}

fn is_leap(year: u32) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

impl DatetimeMatch {
    /// `match_to_datetime`: `None` where `date(year, month, day)` raises `ValueError` (year 0, 30 February).
    pub(crate) fn to_datetime(&self) -> Option<Datetime> {
        let max_day = match self.month {
            2 if is_leap(self.year) => 29,
            2 => 28,
            4 | 6 | 9 | 11 => 30,
            _ => 31,
        };
        if self.year == 0 || self.day > max_day {
            return None;
        }
        let date = Date {
            year: u16::try_from(self.year).ok()?,
            month: u8::try_from(self.month).ok()?,
            day: u8::try_from(self.day).ok()?,
        };
        Some(match self.time {
            None => Datetime::Date(date),
            Some((t, None)) => Datetime::Local(date, t),
            Some((t, Some(off))) => Datetime::Offset(date, t, off),
        })
    }
}
