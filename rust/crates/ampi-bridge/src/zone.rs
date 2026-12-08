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
use std::path::{Path, PathBuf};

use jiff::tz::TimeZone;

use crate::pathlib::{Crash, crash_io, normpath};

/// Python's default `TZPATH` on Linux (`sysconfig.get_config_var("TZPATH")`).
pub const DEFAULT_TZPATH: [&str; 4] = [
    "/usr/share/zoneinfo",
    "/usr/lib/zoneinfo",
    "/usr/share/lib/zoneinfo",
    "/etc/zoneinfo",
];

/// Why `zone(name)` raised. The config turns all of these but [`ZoneError::Crash`] into `unknown timezone ...`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ZoneError {
    /// `ValueError`: the key is not a normalised relative path inside the search path, or the file is not TZif.
    Invalid(String),
    /// `ZoneInfoNotFoundError`.
    NotFound(String),
    /// An exception that `config` does not catch: the file is there but cannot be opened (`PermissionError`).
    Crash(Crash),
}

impl std::fmt::Display for ZoneError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Invalid(m) | Self::NotFound(m) => f.write_str(m),
            Self::Crash(c) => write!(f, "{c}"),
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
            let bytes = std::fs::read(&file)
                .map_err(|e| ZoneError::Crash(crash_io(&e, &file.to_string_lossy())))?;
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

/// The zone `datetime.now()` (glibc `localtime`) uses: `TZ` (a zone file name, under the zoneinfo directory or by its
/// path; empty means UTC), else `/etc/localtime`. Anything unreadable is UTC, as in libc.
#[must_use]
pub fn local() -> TimeZone {
    local_in(
        std::env::var("TZ").ok().as_deref(),
        Path::new("/usr/share/zoneinfo"),
    )
}

fn local_in(tz: Option<&str>, zoneinfo: &Path) -> TimeZone {
    let load = |file: &Path, name: &str| -> Option<TimeZone> {
        let bytes = std::fs::read(file).ok()?;
        TimeZone::tzif(name, &bytes).ok()
    };
    let found = match tz {
        Some(t) => {
            let t = t.strip_prefix(':').unwrap_or(t);
            if t.is_empty() {
                None
            } else if t.starts_with('/') {
                load(Path::new(t), t)
            } else {
                load(&zoneinfo.join(t), t)
            }
        }
        None => load(Path::new("/etc/localtime"), "localtime"),
    };
    found.unwrap_or(TimeZone::UTC)
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used)]
    use super::*;

    #[test]
    fn the_local_zone_is_tz_then_etc_localtime_then_utc() {
        let athens = zone("Europe/Athens").unwrap();
        let dir = std::env::temp_dir().join(format!("ampi-localzone-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("Europe")).unwrap();
        let bytes = std::fs::read(
            tzpath(None)
                .iter()
                .map(|d| d.join("Europe/Athens"))
                .find(|f| f.is_file())
                .unwrap(),
        )
        .unwrap();
        std::fs::write(dir.join("Europe/Athens"), bytes).unwrap();
        let t = jiff::Timestamp::from_second(1_700_000_000).unwrap(); // 2023-11-14 22:13:20 UTC
        let hour = |z: &TimeZone| t.to_zoned(z.clone()).hour();
        assert_eq!(hour(&local_in(Some("Europe/Athens"), &dir)), hour(&athens));
        assert_eq!(hour(&local_in(Some(":Europe/Athens"), &dir)), 0);
        assert_eq!(hour(&local_in(Some(""), &dir)), 22);
        assert_eq!(hour(&local_in(Some("No/Such"), &dir)), 22);
        std::fs::remove_dir_all(&dir).unwrap();
    }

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

    #[test]
    fn an_unreadable_file_is_a_permission_error_not_an_unknown_zone() {
        use std::os::unix::fs::PermissionsExt;
        if rustix::process::getuid().as_raw() == 0 {
            return; // root reads everything
        }
        let dir = std::env::temp_dir().join(format!("ampi-zone-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join("Locked");
        std::fs::write(&file, "TZif").unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o000)).unwrap();
        let got = zone_in("Locked", std::slice::from_ref(&dir));
        std::fs::remove_dir_all(&dir).unwrap();
        assert_eq!(
            got.unwrap_err(),
            ZoneError::Crash(Crash {
                error_type: "PermissionError",
                message: format!("[Errno 13] Permission denied: '{}'", file.display()),
            })
        );
    }
}
