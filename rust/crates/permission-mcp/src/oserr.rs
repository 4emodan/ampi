//! Python's `str(OSError)` for the errors a Unix socket can raise: `[Errno N] <glibc strerror text>`.

use std::io;

/// glibc's `strerror` text for the errno values that can occur while connecting to, writing to and reading from a
/// Unix socket (and what Python prints for them).
#[must_use]
pub fn strerror(errno: i32) -> String {
    let text = match errno {
        1 => "Operation not permitted",
        2 => "No such file or directory",
        4 => "Interrupted system call",
        5 => "Input/output error",
        9 => "Bad file descriptor",
        11 => "Resource temporarily unavailable",
        12 => "Cannot allocate memory",
        13 => "Permission denied",
        20 => "Not a directory",
        21 => "Is a directory",
        22 => "Invalid argument",
        23 => "Too many open files in system",
        24 => "Too many open files",
        32 => "Broken pipe",
        36 => "File name too long",
        38 => "Function not implemented",
        40 => "Too many levels of symbolic links",
        88 => "Socket operation on non-socket",
        91 => "Protocol wrong type for socket",
        95 => "Operation not supported",
        97 => "Address family not supported by protocol",
        98 => "Address already in use",
        104 => "Connection reset by peer",
        105 => "No buffer space available",
        107 => "Transport endpoint is not connected",
        110 => "Connection timed out",
        111 => "Connection refused",
        _ => return format!("Unknown error {errno}"),
    };
    text.to_owned()
}

/// `str(OSError(errno, strerror(errno)))`.
#[must_use]
pub fn os_error_text(errno: i32) -> String {
    format!("[Errno {errno}] {}", strerror(errno))
}

/// Python's text for an `io::Error`. While a call waits on a socket with a timeout (`io` is true), a timeout is
/// `socket.timeout` and reads `timed out`.
#[must_use]
pub fn io_error_text(err: &io::Error, during_io: bool) -> String {
    if during_io
        && matches!(
            err.kind(),
            io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
        )
    {
        return "timed out".to_owned();
    }
    match err.raw_os_error() {
        Some(errno) => os_error_text(errno),
        None => err.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_texts_the_contract_pins() {
        assert_eq!(os_error_text(2), "[Errno 2] No such file or directory");
        assert_eq!(os_error_text(111), "[Errno 111] Connection refused");
        assert_eq!(os_error_text(13), "[Errno 13] Permission denied");
        assert_eq!(os_error_text(22), "[Errno 22] Invalid argument");
        assert_eq!(os_error_text(32), "[Errno 32] Broken pipe");
        assert_eq!(os_error_text(104), "[Errno 104] Connection reset by peer");
    }

    #[test]
    fn unknown_errnos_and_timeouts() {
        assert_eq!(os_error_text(999), "[Errno 999] Unknown error 999");
        let timeout = io::Error::from_raw_os_error(11);
        assert_eq!(io_error_text(&timeout, true), "timed out");
        assert_eq!(
            io_error_text(&timeout, false),
            "[Errno 11] Resource temporarily unavailable"
        );
        assert_eq!(
            io_error_text(&io::Error::from_raw_os_error(2), true),
            "[Errno 2] No such file or directory"
        );
    }
}
