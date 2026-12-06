//! A minimal logger to stderr (journald stamps the time). Nothing here ever receives a request's query.

use log::{LevelFilter, Log, Metadata, Record};

struct Stderr;

impl Log for Stderr {
    fn enabled(&self, _: &Metadata<'_>) -> bool {
        true
    }

    fn log(&self, r: &Record<'_>) {
        eprintln!("{} {}", r.level(), r.args());
    }

    fn flush(&self) {}
}

static LOGGER: Stderr = Stderr;

/// Info and above, once.
pub fn init() {
    if log::set_logger(&LOGGER).is_ok() {
        log::set_max_level(LevelFilter::Info);
    }
}
