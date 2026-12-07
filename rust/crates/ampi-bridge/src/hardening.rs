//! `make_undumpable` (`main.py:134-146`): `PR_SET_DUMPABLE = 0`.
//!
//! `/proc/<pid>/environ`, `/mem` and the like of this process become root-only, so the claude runs (same Unix user)
//! cannot read the bot token from the bridge's environment or memory and cannot impersonate the bridge to
//! ampi-tools. Linux only. The Rust binary does this first thing in `main`, before the arguments are looked at
//! (Python does it in `serve`, after the config; the difference is only that `--check` is protected too).

use rustix::process::{DumpableBehavior, dumpable_behavior, set_dumpable_behavior};

/// Makes the process non-dumpable; whether it worked.
#[must_use]
pub fn make_undumpable() -> bool {
    set_dumpable_behavior(DumpableBehavior::NotDumpable).is_ok()
}

/// Whether the process is non-dumpable now (`prctl(PR_GET_DUMPABLE)` is 0).
#[must_use]
pub fn is_undumpable() -> bool {
    matches!(dumpable_behavior(), Ok(DumpableBehavior::NotDumpable))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_flag_is_cleared() {
        assert!(make_undumpable());
        assert!(is_undumpable());
    }
}
