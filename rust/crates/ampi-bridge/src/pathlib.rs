//! The parts of Python 3.12's `pathlib` and `os.path` that `config.py` leans on, for POSIX paths:
//! `PurePosixPath(str)` normalisation, `expanduser`, `normpath` and `realpath` (`Path.resolve()`).
//!
//! What matters for byte-identical output (`--check` prints `workspace {p.workspace}`):
//!
//! * an absolute path from the config is **not** resolved, only normalised the way `pathlib` does (repeated slashes
//!   and `.` parts go, `..` stays, exactly two leading slashes stay two, a trailing slash goes);
//! * a relative one is joined to the config file's directory and resolved with `os.path.realpath(strict=False)`,
//!   symlinks followed, a missing tail kept.

use std::collections::HashMap;
use std::ffi::OsStr;
use std::fmt;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

/// A failure that Python does not catch: the traceback and exit status 1.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Crash {
    /// `type(exception).__name__`.
    pub error_type: &'static str,
    /// `str(exception)`.
    pub message: String,
}

impl fmt::Display for Crash {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.error_type, self.message)
    }
}

impl std::error::Error for Crash {}

/// What the process around the loader provides: Python reads `os.environ["HOME"]` and `os.getcwd()` itself, and the
/// tests must be able to say what they are.
#[derive(Debug, Clone)]
pub struct Host {
    /// `os.environ.get("HOME")`.
    pub home: Option<String>,
    /// `os.getcwd()`.
    pub cwd: PathBuf,
    /// The password file `expanduser` falls back to (`/etc/passwd`).
    pub passwd: PathBuf,
    /// `os.getuid()`.
    pub uid: u32,
}

impl Host {
    /// This process.
    ///
    /// # Errors
    /// The working directory is gone (`FileNotFoundError` in Python, at the first use).
    pub fn process() -> Result<Self, Crash> {
        let cwd = std::env::current_dir().map_err(|e| crash_os("FileNotFoundError", &e, None))?;
        Ok(Self {
            home: std::env::var_os("HOME").map(|v| v.to_string_lossy().into_owned()),
            cwd,
            passwd: PathBuf::from("/etc/passwd"),
            uid: rustix::process::getuid().as_raw(),
        })
    }
}

/// `str(OSError)`: `[Errno 2] No such file or directory: 'x'`.
pub(crate) fn crash_os(error_type: &'static str, e: &std::io::Error, file: Option<&str>) -> Crash {
    let (n, text) = os_error_parts(e);
    let message = match file {
        Some(f) => format!("[Errno {n}] {text}: {}", watch_spec::py::repr(f)),
        None => format!("[Errno {n}] {text}"),
    };
    Crash {
        error_type,
        message,
    }
}

/// The errno and `os.strerror` text of an I/O error (Rust appends ` (os error N)` to the same libc text).
pub(crate) fn os_error_parts(e: &std::io::Error) -> (i32, String) {
    let n = e.raw_os_error().unwrap_or(0);
    let shown = e.to_string();
    let text = shown
        .strip_suffix(&format!(" (os error {n})"))
        .unwrap_or(&shown)
        .to_owned();
    (n, text)
}

/// `str(PurePosixPath(s))`.
#[must_use]
pub fn path_str(s: &str) -> String {
    let (root, rest) = split_root(s);
    let parts: Vec<&str> = rest
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    let body = parts.join("/");
    if root.is_empty() && body.is_empty() {
        ".".to_owned()
    } else {
        format!("{root}{body}")
    }
}

/// `posixpath.splitroot`: `""`, `"/"` or (exactly two leading slashes) `"//"`.
fn split_root(s: &str) -> (&'static str, &str) {
    if !s.starts_with('/') {
        ("", s)
    } else if !s[1..].starts_with('/') || s[2..].starts_with('/') {
        ("/", &s[1..])
    } else {
        ("//", &s[2..])
    }
}

/// `PurePosixPath(s).is_absolute()`.
#[must_use]
pub fn is_absolute(s: &str) -> bool {
    s.starts_with('/')
}

/// `Path(s).expanduser()` as a string.
///
/// # Errors
/// `RuntimeError("Could not determine home directory.")` for a `~` that Python cannot expand (an unknown user,
/// or no home at all).
pub fn expanduser(s: &str, host: &Host) -> Result<String, Crash> {
    let p = path_str(s);
    if is_absolute(&p) || !p.starts_with('~') {
        return Ok(p);
    }
    let (first, rest) = p.split_once('/').map_or((p.as_str(), ""), |(a, b)| (a, b));
    let Some(home) = posix_expanduser(first, host) else {
        return Err(Crash {
            error_type: "RuntimeError",
            message: "Could not determine home directory.".to_owned(),
        });
    };
    let joined = if rest.is_empty() {
        path_str(&home)
    } else {
        // parse(homedir) + the rest of the parts
        let base = path_str(&home);
        let rest_parts: Vec<&str> = rest
            .split('/')
            .filter(|x| !x.is_empty() && *x != ".")
            .collect();
        let base_sep = if base == "/" || base == "//" || base.is_empty() {
            ""
        } else {
            "/"
        };
        if rest_parts.is_empty() {
            base
        } else {
            format!("{base}{base_sep}{}", rest_parts.join("/"))
        }
    };
    Ok(joined)
}

/// `os.path.expanduser(first)` for the first part (`~` or `~name`); `None` where Python leaves it as it was.
fn posix_expanduser(first: &str, host: &Host) -> Option<String> {
    let home = if first == "~" {
        match &host.home {
            Some(h) => h.clone(),
            None => passwd_lookup(host, &Who::Uid(host.uid))?,
        }
    } else {
        passwd_lookup(host, &Who::Name(&first[1..]))?
    };
    let trimmed = home.trim_end_matches('/');
    if trimmed.is_empty() {
        Some("/".to_owned())
    } else {
        Some(trimmed.to_owned())
    }
}

enum Who<'a> {
    Uid(u32),
    Name(&'a str),
}

/// `pwd.getpwuid` / `pwd.getpwnam`: the home directory field of a line of the password file.
fn passwd_lookup(host: &Host, who: &Who<'_>) -> Option<String> {
    let text = std::fs::read(&host.passwd).ok()?;
    let text = String::from_utf8_lossy(&text);
    for line in text.lines() {
        let f: Vec<&str> = line.split(':').collect();
        if f.len() < 6 {
            continue;
        }
        let hit = match who {
            Who::Uid(u) => f.get(2).and_then(|x| x.parse::<u32>().ok()) == Some(*u),
            Who::Name(n) => f.first() == Some(n),
        };
        if hit {
            return f.get(5).map(|s| (*s).to_owned());
        }
    }
    None
}

/// `posixpath.normpath`, on bytes.
#[must_use]
pub fn normpath(path: &[u8]) -> Vec<u8> {
    if path.is_empty() {
        return b".".to_vec();
    }
    let mut initial = usize::from(path.starts_with(b"/"));
    if initial == 1 && path.starts_with(b"//") && !path.starts_with(b"///") {
        initial = 2;
    }
    let mut comps: Vec<&[u8]> = Vec::new();
    for comp in path.split(|b| *b == b'/') {
        if comp.is_empty() || comp == b"." {
            continue;
        }
        if comp != b".."
            || (initial == 0 && comps.is_empty())
            || comps.last().is_some_and(|l| *l == b"..")
        {
            comps.push(comp);
        } else if !comps.is_empty() {
            comps.pop();
        }
    }
    let mut out = vec![b'/'; initial];
    out.extend(comps.join(&b'/'));
    if out.is_empty() { b".".to_vec() } else { out }
}

/// `posixpath.join(a, b)` on bytes (an absolute `b` replaces `a`).
fn join(a: &[u8], b: &[u8]) -> Vec<u8> {
    if b.starts_with(b"/") {
        return b.to_vec();
    }
    let mut out = a.to_vec();
    if !out.is_empty() && !out.ends_with(b"/") {
        out.push(b'/');
    }
    out.extend_from_slice(b);
    out
}

/// `posixpath.split` on bytes: `(head, tail)`, the head without its trailing slashes unless it is all slashes.
fn split(p: &[u8]) -> (Vec<u8>, Vec<u8>) {
    let i = p.iter().rposition(|b| *b == b'/').map_or(0, |i| i + 1);
    let (head, tail) = p.split_at(i);
    let mut head = head.to_vec();
    if !head.is_empty() && head.iter().any(|b| *b != b'/') {
        while head.ends_with(b"/") {
            head.pop();
        }
    }
    (head, tail.to_vec())
}

/// `os.path.realpath(path, strict=False)` (what `Path.resolve()` calls in 3.12), a port of `posixpath._joinrealpath`.
///
/// # Errors
/// What Python lets out: a working directory that is gone (`FileNotFoundError`) and a path with a NUL byte
/// (`ValueError`).
pub fn realpath(path: &[u8], host: &Host) -> Result<Vec<u8>, Crash> {
    if path.contains(&0) {
        return Err(Crash {
            error_type: "ValueError",
            message: "embedded null byte".to_owned(),
        });
    }
    let mut seen: HashMap<Vec<u8>, Option<Vec<u8>>> = HashMap::new();
    let (resolved, _) = join_real(Vec::new(), path, &mut seen, &host.cwd);
    // abspath
    let abs = if resolved.starts_with(b"/") {
        resolved
    } else {
        join(host.cwd.as_os_str().as_bytes(), &resolved)
    };
    Ok(normpath(&abs))
}

/// `Path(p).resolve()` (3.12): [`realpath`], then a `stat` of the result, which is what turns a symlink loop into
/// `RuntimeError` (`realpath` itself does not raise in non-strict mode).
///
/// # Errors
/// As [`realpath`], and `RuntimeError("Symlink loop from ...")`.
pub fn resolve(path: &[u8], host: &Host) -> Result<Vec<u8>, Crash> {
    let real = realpath(path, host)?;
    if let Err(e) = std::fs::metadata(host.cwd.join(OsStr::from_bytes(&real)))
        && e.raw_os_error() == Some(40)
    {
        return Err(Crash {
            error_type: "RuntimeError",
            message: format!(
                "Symlink loop from {}",
                watch_spec::py::repr(&String::from_utf8_lossy(&real))
            ),
        });
    }
    Ok(real)
}

fn join_real(
    mut path: Vec<u8>,
    rest: &[u8],
    seen: &mut HashMap<Vec<u8>, Option<Vec<u8>>>,
    cwd: &Path,
) -> (Vec<u8>, bool) {
    let mut rest = rest;
    let stripped;
    if rest.starts_with(b"/") {
        let n = rest.iter().take_while(|b| **b == b'/').count();
        stripped = rest[n..].to_vec();
        rest = &stripped;
        path = b"/".to_vec();
    }
    let mut remaining: Vec<u8> = rest.to_vec();
    while !remaining.is_empty() {
        let (name, tail) = match remaining.iter().position(|b| *b == b'/') {
            Some(i) => (remaining[..i].to_vec(), remaining[i + 1..].to_vec()),
            None => (remaining.clone(), Vec::new()),
        };
        remaining = tail;
        if name.is_empty() || name == b"." {
            continue;
        }
        if name == b".." {
            if path.is_empty() {
                path = b"..".to_vec();
            } else {
                let (head, last) = split(&path);
                path = head;
                if last == b".." {
                    path = join(&join(&path, b".."), b"..");
                }
            }
            continue;
        }
        let newpath = join(&path, &name);
        // a relative path is looked up from the host's working directory (the process's own, outside the tests)
        let on_disk = cwd.join(OsStr::from_bytes(&newpath));
        let target = std::fs::symlink_metadata(&on_disk)
            .ok()
            .filter(|m| m.file_type().is_symlink())
            .and_then(|_| std::fs::read_link(&on_disk).ok());
        let Some(target) = target else {
            path = newpath;
            continue;
        };
        if let Some(prev) = seen.get(&newpath) {
            if let Some(p) = prev {
                path = p.clone();
                continue;
            }
            return (join(&newpath, &remaining), false);
        }
        seen.insert(newpath.clone(), None);
        let (p, ok) = join_real(path.clone(), target.as_os_str().as_bytes(), seen, cwd);
        path = p;
        if !ok {
            return (join(&path, &remaining), false);
        }
        seen.insert(newpath, Some(path.clone()));
    }
    (path, true)
}

/// `Path(p).is_file()`: follows symlinks; false for anything that cannot be examined.
#[must_use]
pub fn is_file(p: &Path) -> bool {
    std::fs::metadata(p).is_ok_and(|m| m.is_file())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn host() -> Host {
        Host {
            home: Some("/home/al/".to_owned()),
            cwd: PathBuf::from("/work"),
            passwd: PathBuf::from("/nonexistent"),
            uid: 1000,
        }
    }

    #[test]
    fn pure_path_strings() {
        assert_eq!(path_str("a//b/./c/"), "a/b/c");
        assert_eq!(path_str(""), ".");
        assert_eq!(path_str("."), ".");
        assert_eq!(path_str("/"), "/");
        assert_eq!(path_str("//x"), "//x");
        assert_eq!(path_str("///x"), "/x");
        assert_eq!(path_str("////"), "/");
        assert_eq!(path_str("/a/../b"), "/a/../b");
    }

    #[test]
    fn normpath_like_python() {
        let n = |s: &str| String::from_utf8_lossy(&normpath(s.as_bytes())).into_owned();
        assert_eq!(n("a/../b"), "b");
        assert_eq!(n("../a"), "../a");
        assert_eq!(n("/.."), "/");
        assert_eq!(n("//a/../.."), "//");
        assert_eq!(n(""), ".");
        assert_eq!(n("a/.."), ".");
    }

    #[test]
    fn tilde() {
        let h = host();
        assert_eq!(expanduser("~/x", &h).unwrap_or_default(), "/home/al/x");
        assert_eq!(expanduser("~", &h).unwrap_or_default(), "/home/al");
        assert_eq!(expanduser("a/~", &h).unwrap_or_default(), "a/~");
        assert!(expanduser("~nobody-here/x", &h).is_err());
    }

    #[test]
    fn realpath_of_a_missing_tail_keeps_it() {
        let h = host();
        let r = realpath(b"a/../b/c", &h).unwrap_or_default();
        assert_eq!(r, b"/work/b/c");
    }
}
