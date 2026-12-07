//! Python's `logging.basicConfig(level=..., format="%(asctime)s %(levelname)s %(name)s: %(message)s")` on stderr.
//!
//! `--log-level` takes a level *name* (`logging._checkLevel`): anything else is a `ValueError` in Python (a traceback,
//! exit status 1). The time is UTC here (Python prints local time; the server runs in UTC).

use std::io::Write;

use jiff::{Timestamp, tz::TimeZone};
use log::{Level, LevelFilter, Log, Metadata, Record};

/// `logging._checkLevel(name.upper())`, as a filter. `CRITICAL` records nothing the bridge logs (it has no critical
/// records), so it is `Off`; `NOTSET` lets everything through.
///
/// # Errors
/// `Unknown level: 'X'` (Python's `ValueError` text).
pub fn parse_level(name: &str) -> Result<LevelFilter, String> {
    let upper = pytext_upper(name);
    Ok(match upper.as_str() {
        "CRITICAL" | "FATAL" => LevelFilter::Off,
        "ERROR" => LevelFilter::Error,
        "WARN" | "WARNING" => LevelFilter::Warn,
        "INFO" => LevelFilter::Info,
        "DEBUG" => LevelFilter::Debug,
        "NOTSET" => LevelFilter::Trace,
        _ => {
            return Err(format!("Unknown level: {}", watch_spec::py::repr(&upper)));
        }
    })
}

/// `str.upper()`, for the level names: only ASCII letters matter, any other text is refused either way.
fn pytext_upper(s: &str) -> String {
    s.chars().flat_map(char::to_uppercase).collect::<String>()
}

struct Stderr;

impl Log for Stderr {
    fn enabled(&self, m: &Metadata<'_>) -> bool {
        m.level() <= log::max_level()
    }

    fn log(&self, r: &Record<'_>) {
        if !self.enabled(r.metadata()) {
            return;
        }
        let level = match r.level() {
            Level::Error => "ERROR",
            Level::Warn => "WARNING",
            Level::Info => "INFO",
            Level::Debug | Level::Trace => "DEBUG",
        };
        let z = Timestamp::now().to_zoned(TimeZone::UTC);
        let _ = writeln!(
            std::io::stderr().lock(),
            "{:04}-{:02}-{:02} {:02}:{:02}:{:02},{:03} {level} {}: {}",
            z.year(),
            z.month(),
            z.day(),
            z.hour(),
            z.minute(),
            z.second(),
            z.millisecond(),
            r.target(),
            r.args()
        );
    }

    fn flush(&self) {}
}

/// Installs the logger with `filter`.
pub fn init(filter: LevelFilter) {
    static LOGGER: Stderr = Stderr;
    // a second call (tests) keeps the first logger and only changes the level
    let _ = log::set_logger(&LOGGER);
    log::set_max_level(filter);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn levels() {
        assert_eq!(parse_level("info"), Ok(LevelFilter::Info));
        assert_eq!(parse_level("Warning"), Ok(LevelFilter::Warn));
        assert_eq!(parse_level("nope"), Err("Unknown level: 'NOPE'".to_owned()));
        assert_eq!(parse_level("10"), Err("Unknown level: '10'".to_owned()));
    }
}
