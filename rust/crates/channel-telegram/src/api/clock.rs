//! Time, injectable (design 6.3): the client and the poll loop sleep through a [`Clock`], so that unit tests check
//! the retry schedule in virtual time ([`ManualClock`]) while the contract tests still check real time.

use std::sync::{Mutex, PoisonError};
use std::time::Duration;

use channel::Fut;

/// Something that can wait.
pub trait Clock: Send + Sync {
    /// Completes after `d`.
    fn sleep<'a>(&'a self, d: Duration) -> Fut<'a, ()>;
}

/// The real clock: `tokio::time::sleep`.
#[derive(Clone, Copy, Debug, Default)]
pub struct TokioClock;

impl Clock for TokioClock {
    fn sleep<'a>(&'a self, d: Duration) -> Fut<'a, ()> {
        Box::pin(tokio::time::sleep(d))
    }
}

/// Virtual time: `sleep` returns at once and records how long it was asked to wait.
#[derive(Debug, Default)]
pub struct ManualClock {
    slept: Mutex<Vec<Duration>>,
}

impl ManualClock {
    /// A clock that has not slept.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Every sleep so far, in order.
    #[must_use]
    pub fn sleeps(&self) -> Vec<Duration> {
        self.slept
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    /// The sleeps in seconds (`f64`), for assertions.
    #[must_use]
    pub fn seconds(&self) -> Vec<f64> {
        self.sleeps().iter().map(Duration::as_secs_f64).collect()
    }

    /// Total virtual time slept.
    #[must_use]
    pub fn elapsed(&self) -> Duration {
        self.sleeps().iter().sum()
    }
}

impl Clock for ManualClock {
    fn sleep<'a>(&'a self, d: Duration) -> Fut<'a, ()> {
        Box::pin(async move {
            self.slept
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push(d);
            // let other tasks run, as a real sleep would
            tokio::task::yield_now().await;
        })
    }
}
