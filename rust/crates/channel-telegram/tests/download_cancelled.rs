//! A download dropped mid-way (a /cancel or shutdown) leaves the `.part` file.
#![allow(clippy::unwrap_used)]
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use channel::Fut;
use channel_telegram::api::{
    Api, DownloadError, Http, HttpRequest, HttpResponse, ManualClock, NetworkKind, TransportError,
};

struct Hang;
impl Http for Hang {
    fn post<'a>(&'a self, _req: HttpRequest) -> Fut<'a, Result<HttpResponse, TransportError>> {
        Box::pin(async { Err(TransportError(NetworkKind::Connect)) })
    }
    fn download<'a>(
        &'a self,
        _path: String,
        dest: &'a Path,
        _idle: Duration,
    ) -> Fut<'a, Result<u16, DownloadError>> {
        Box::pin(async move {
            std::fs::write(dest, b"HALF").unwrap();
            std::future::pending::<()>().await;
            Ok(200)
        })
    }
}

#[tokio::test]
async fn a_cancelled_download_leaves_its_part_file() {
    let api = Api::new("1:S", Arc::new(Hang), Arc::new(ManualClock::new()));
    let dir = std::env::temp_dir().join(format!("2drevA-part-{}", std::process::id()));
    let dest = dir.join("inbox").join("x.jpg");
    let r = tokio::time::timeout(Duration::from_millis(200), api.download_file("p", &dest)).await;
    assert!(r.is_err());
    let left = dest.with_file_name("x.jpg.part").exists();
    std::fs::remove_dir_all(&dir).ok();
    assert!(!left, "the .part file was left behind");
}
