//! The accept loop around the socket systemd activated: at most 12 connections at once, each held by a
//! semaphore permit from accept to close (dash.py's WORKERS, P8). One request per connection, as dash.py.

use std::io;
use std::sync::Arc;
use std::time::Duration;

use hyper::server::conn::http1;
use hyper_util::rt::{TokioIo, TokioTimer};
use hyper_util::service::TowerToHyperService;
use tokio::net::UnixListener;
use tokio::sync::Semaphore;

use crate::app::{App, router};

pub const CONNECTIONS: usize = 12;
const HEAD_TIMEOUT: Duration = Duration::from_secs(10);
/// A whole connection: a slow client cannot hold one of the twelve places for ever.
const CONNECTION_TIMEOUT: Duration = Duration::from_secs(60);

pub async fn serve(listener: UnixListener, app: Arc<App>) -> io::Result<()> {
    serve_with(listener, app, CONNECTIONS).await
}

pub async fn serve_with(
    listener: UnixListener,
    app: Arc<App>,
    connections: usize,
) -> io::Result<()> {
    let router = router(app);
    let places = Arc::new(Semaphore::new(connections));
    loop {
        // The permit comes first: the 13th connection waits in the socket's queue, as with dash.py.
        let permit = places
            .clone()
            .acquire_owned()
            .await
            .map_err(|_| io::Error::other("semaphore closed"))?;
        let stream = match listener.accept().await {
            Ok((s, _)) => s,
            Err(e) => {
                log::warn!("accept: {e}");
                tokio::time::sleep(Duration::from_millis(50)).await;
                continue;
            }
        };
        let service = TowerToHyperService::new(router.clone());
        tokio::spawn(async move {
            let conn = http1::Builder::new()
                .timer(TokioTimer::new())
                .header_read_timeout(HEAD_TIMEOUT)
                .keep_alive(false)
                .serve_connection(TokioIo::new(stream), service);
            match tokio::time::timeout(CONNECTION_TIMEOUT, conn).await {
                Ok(Ok(())) | Err(_) => {}
                Ok(Err(e)) => log::debug!("connection: {e}"),
            }
            drop(permit);
        });
    }
}
