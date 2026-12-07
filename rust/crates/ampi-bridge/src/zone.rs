//! `config.zone(name)` (`config.py:34`): `timezone.utc` for `"UTC"`, else `ZoneInfo(name)`.
//!
//! `ZoneInfo` takes a key, checks it as a relative, normalised path (`zoneinfo._tzpath._validate_tzfile_path`), looks
//! for a regular file of that name in the time zone search path (`TZPATH`) and parses it as TZif. The same rules are
//! applied here, and the TZif file is read by `jiff`.
//!
//! One difference: Python falls back to the `tzdata` package from PyPI when the system has no such file; this does
//! not (the server has the system database).

use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::PathBuf;

use jiff::tz::TimeZone;

use crate::pathlib::normpath;

/// Python's default `TZPATH` on Linux (`sysconfig.get_config_var("TZPATH")`).
pub const DEFAULT_TZPATH: [&str; 4] = [
    "/usr/share/zoneinfo",
    "/usr/lib/zoneinfo",
    "/usr/share/lib/zoneinfo",
    "/etc/zoneinfo",
];

/// Why `zone(name)` raised. The config turns every one of these into `unknown timezone ...`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ZoneError {
    /// `ValueError`: the key is not a normalised relative path inside the search path, or the file is not TZif.
    Invalid(String),
    /// `ZoneInfoNotFoundError`.
    NotFound(String),
}

impl std::fmt::Display for ZoneError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Invalid(m) | Self::NotFound(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for ZoneError {}

/// `_tzpath.reset_tzpath()` for the environment variable `PYTHONTZPATH` (`None`: not set): its absolute entries, or
/// the defaults.
#[must_use]
pub fn tzpath(env: Option<&str>) -> Vec<PathBuf> {
    match env {
        Some(v) => v
            .split(':')
            .filter(|p| p.starts_with('/'))
            .map(PathBuf::from)
            .collect(),
        None => DEFAULT_TZPATH.iter().map(PathBuf::from).collect(),
    }
}

/// `_validate_tzfile_path(key)`.
fn validate(key: &str) -> Result<(), ZoneError> {
    if key.starts_with('/') {
        return Err(ZoneError::Invalid(format!(
            "ZoneInfo keys may not be absolute paths, got: {key}"
        )));
    }
    let normalised = normpath(key.as_bytes());
    if normalised.len() != key.len() {
        return Err(ZoneError::Invalid(format!(
            "ZoneInfo keys must be normalized relative paths, got: {key}"
        )));
    }
    // normpath(join("_/", new_path)) must still start with "_/"
    let mut joined = b"_/".to_vec();
    joined.extend_from_slice(&normalised);
    if !normpath(&joined).starts_with(b"_/") {
        return Err(ZoneError::Invalid(format!(
            "ZoneInfo keys must refer to subdirectories of TZPATH, got: {key}"
        )));
    }
    Ok(())
}

/// `zone(name)`, with the search path given (see [`tzpath`]).
///
/// # Errors
/// [`ZoneError`] where Python raises `ValueError` or `ZoneInfoNotFoundError`.
pub fn zone_in(name: &str, path: &[PathBuf]) -> Result<TimeZone, ZoneError> {
    if name == "UTC" {
        return Ok(TimeZone::UTC);
    }
    validate(name)?;
    if name.contains('\0') {
        // os.path.isfile is False for a path with a NUL; the tzdata fallback then has no such resource
        return Err(ZoneError::NotFound(format!(
            "No time zone found with key {name}"
        )));
    }
    for dir in path {
        let file = dir.join(OsStr::from_bytes(name.as_bytes()));
        if std::fs::metadata(&file).is_ok_and(|m| m.is_file()) {
            let bytes = std::fs::read(&file).map_err(|e| ZoneError::Invalid(e.to_string()))?;
            return TimeZone::tzif(name, &bytes)
                .map_err(|e| ZoneError::Invalid(format!("Invalid TZif file: {e}")));
        }
    }
    Err(ZoneError::NotFound(format!(
        "No time zone found with key {name}"
    )))
}

/// `zone(name)` with the search path of this process (`PYTHONTZPATH` or the defaults).
///
/// # Errors
/// As [`zone_in`].
pub fn zone(name: &str) -> Result<TimeZone, ZoneError> {
    let env = std::env::var("PYTHONTZPATH").ok();
    zone_in(name, &tzpath(env.as_deref()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys() {
        assert!(zone("UTC").is_ok());
        assert!(zone("Europe/Athens").is_ok());
        for bad in [
            "",
            ".",
            "..",
            "/etc/localtime",
            "../etc/passwd",
            "Europe//Athens",
            "Europe/",
            "Europe/../Europe/Athens",
            "Mars/Olympus",
            "europe/athens",
            "Europe",
            "utc",
            "zone.tab",
        ] {
            assert!(zone(bad).is_err(), "{bad:?}");
        }
    }
}
