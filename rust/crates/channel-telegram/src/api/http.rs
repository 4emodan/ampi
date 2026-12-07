//! The HTTP layer under the Bot API client: a small trait ([`Http`]) and its hyper implementation
//! ([`HyperHttp`]), design section 6.1 and 6.2.
//!
//! * hyper 1 with `hyper-util`'s legacy client, `hyper-rustls` with the **ring** provider (not aws-lc-rs),
//!   HTTP/1.1 only, keep-alive on (idle connections are dropped after 5 s, which is httpx's default).
//! * Trust roots come from `rustls-native-certs`, which honours `SSL_CERT_FILE` and `SSL_CERT_DIR` (and uses
//!   them *instead of* the platform store when set). That is the harness seam: the fake Telegram server's
//!   certificate is injected through it. Bundled roots (`webpki-roots`) would make the seam impossible.
//! * **Proxy variables are ignored.** Python's `urllib`/httpx honour `HTTP(S)_PROXY`; no proxy support is compiled
//!   in here (the harness sets them to a closed port with `NO_PROXY=127.0.0.1,localhost`, R12, to prove the bridge
//!   does not leak to a real network; on the server there is no proxy). If a proxy is ever needed it is a
//!   follow-up and a config key.
//! * Errors are reduced to [`NetworkKind`] words; no hyper, rustls or `io` text (which can hold the URL, and the
//!   URL holds the token) is ever formatted into a message.
//! * Timeouts are httpx's: `timeout=T` is **per operation**, not a deadline for the whole request. A POST allows `T`
//!   to connect, `T` for each chunk of the body to be taken by the socket (the body is handed over in 64 KiB frames
//!   and hyper asks for the next one when the previous is written), `T` from the last chunk to the first byte of the
//!   reply, and `T` for each chunk of the reply. So a 300 s upload that keeps moving is never cut off, and one that
//!   stalls for 300 s is. Long polling is the same rule with `T` = 65 s: the 50 s the server holds the request is
//!   inside the wait for the first byte. (Two approximations: hyper may poll a frame ahead of the socket by its write
//!   buffer, about 400 KiB, so a stalled write is noticed a buffer later than httpx would; and the connect wait and
//!   the write waits share one clock that restarts at each chunk.) A download's `timeout` is per chunk, as before.
//! * No `User-Agent` and no `Accept-Encoding` header are sent (httpx sends `python-httpx/<version>`, `gzip, deflate`
//!   and `Accept: */*`); the Bot API does not look at them and replies are not compressed.
//! * Trust roots are the operating system's store when `SSL_CERT_FILE` is not set (Python's httpx uses `certifi`'s
//!   bundle, so a root that is in one and not the other is a difference); `SSL_CERT_FILE` is honoured like httpx.

use std::convert::Infallible;
use std::error::Error as StdError;
use std::io::Write;
use std::path::Path;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::task::{Context, Poll};
use std::time::Duration;

use channel::Fut;
use http_body_util::BodyExt;
use hyper::body::{Body, Bytes, Frame, Incoming, SizeHint};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::{TokioExecutor, TokioTimer};
use rustls::pki_types::CertificateDer;
use rustls::pki_types::pem::PemObject;

use super::error::NetworkKind;

/// A POST of a finished body.
#[derive(Clone)]
pub struct HttpRequest {
    /// The path after the base URL, `/bot<token>/<method>` (it holds the token: never log it; `Debug` hides it).
    pub path: String,
    /// `Content-Type`.
    pub content_type: String,
    /// The body.
    pub body: Vec<u8>,
    /// httpx's `timeout=`: the longest wait for each operation (connect, each chunk written, each chunk read), not a
    /// deadline for the whole request. See the module documentation.
    pub timeout: Duration,
}

/// The path with the token left out: `/bot<token>/getMe` for `/bot123:secret/getMe`.
fn redact_path(path: &str) -> String {
    path.split('/')
        .map(|seg| {
            if seg.starts_with("bot") && seg.contains(':') {
                "bot<token>"
            } else {
                seg
            }
        })
        .collect::<Vec<_>>()
        .join("/")
}

impl std::fmt::Debug for HttpRequest {
    /// By hand because `path` holds the bot token (and the body can be a whole file): the token is replaced and
    /// the body is only counted.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HttpRequest")
            .field("path", &redact_path(&self.path))
            .field("content_type", &self.content_type)
            .field("body", &format_args!("{} bytes", self.body.len()))
            .field("timeout", &self.timeout)
            .finish()
    }
}

/// When the body of a request last moved, so that a stall can be told from a slow transfer.
struct Progress {
    base: tokio::time::Instant,
    last: AtomicU64,
}

impl Progress {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            base: tokio::time::Instant::now(),
            last: AtomicU64::new(0),
        })
    }

    fn touch(&self) {
        let ns = u64::try_from(self.base.elapsed().as_nanos()).unwrap_or(u64::MAX);
        self.last.store(ns, Ordering::Relaxed);
    }

    /// Completes once nothing has moved for `idle` (the connect wait counts from the start).
    async fn stalled(&self, idle: Duration) {
        loop {
            let last = self.last.load(Ordering::Relaxed);
            tokio::time::sleep_until(self.base + Duration::from_nanos(last) + idle).await;
            if self.last.load(Ordering::Relaxed) == last {
                return;
            }
        }
    }
}

/// The largest piece of the body handed to hyper at once.
const BODY_FRAME: usize = 64 * 1024;

/// A request body that goes out in frames and notes each time hyper asks for the next one.
struct ProgressBody {
    data: Bytes,
    progress: Arc<Progress>,
}

impl Body for ProgressBody {
    type Data = Bytes;
    type Error = Infallible;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        _cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Infallible>>> {
        self.progress.touch();
        if self.data.is_empty() {
            return Poll::Ready(None);
        }
        let n = self.data.len().min(BODY_FRAME);
        let chunk = self.data.split_to(n);
        Poll::Ready(Some(Ok(Frame::data(chunk))))
    }

    fn is_end_stream(&self) -> bool {
        self.data.is_empty()
    }

    fn size_hint(&self) -> SizeHint {
        SizeHint::with_exact(u64::try_from(self.data.len()).unwrap_or(u64::MAX))
    }
}

/// What came back.
#[derive(Clone, Debug)]
pub struct HttpResponse {
    /// The status code (Python's client does not look at it: the body decides).
    pub status: u16,
    /// The whole body.
    pub body: Vec<u8>,
}

/// A failure of the transport, as a fixed word.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TransportError(pub NetworkKind);

/// A failed download.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum DownloadError {
    /// The network.
    Transport(TransportError),
    /// Writing the file (the operating system's words).
    Io(String),
}

/// What the client needs from HTTP.
pub trait Http: Send + Sync {
    /// POSTs a body and reads the whole reply.
    fn post<'a>(&'a self, req: HttpRequest) -> Fut<'a, Result<HttpResponse, TransportError>>;

    /// GETs `path` and, if the status is 200, writes the body to `dest` (created, replaced). Returns the status.
    /// `idle` is the longest wait for the reply or for the next chunk.
    fn download<'a>(
        &'a self,
        path: String,
        dest: &'a Path,
        idle: Duration,
    ) -> Fut<'a, Result<u16, DownloadError>>;
}

/// Which certificates to trust.
#[derive(Clone, Debug)]
pub enum Roots {
    /// The platform store, or what `SSL_CERT_FILE` / `SSL_CERT_DIR` name when set (the harness seam).
    Native,
    /// These PEM certificates (for tests that cannot set the environment).
    Pem(Vec<u8>),
}

/// Why a client could not be built.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BuildError(pub String);

impl std::fmt::Display for BuildError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "cannot build the HTTP client: {}", self.0)
    }
}

impl StdError for BuildError {}

/// The hyper client.
pub struct HyperHttp {
    client: Client<HttpsConnector<HttpConnector>, ProgressBody>,
    base: String,
}

/// The longest reply body read (Python reads without a limit; getUpdates and the other replies are small).
const MAX_REPLY: usize = 64 * 1024 * 1024;

impl HyperHttp {
    /// A client for `base` (`https://api.telegram.org`, a trailing `/` is dropped, `telegram.py:34`).
    /// `allow_plain_http` lets `http://` URLs through, for loopback tests; the bridge passes `false` (the config
    /// accepts only https).
    ///
    /// # Errors
    /// [`BuildError`] if no trusted certificate could be loaded or the TLS configuration is refused.
    pub fn new(base: &str, roots: &Roots, allow_plain_http: bool) -> Result<Self, BuildError> {
        let mut store = rustls::RootCertStore::empty();
        match roots {
            Roots::Native => {
                let loaded = rustls_native_certs::load_native_certs();
                for cert in loaded.certs {
                    // a certificate rustls cannot use is skipped, as the crate advises
                    let _ = store.add(cert);
                }
                if store.is_empty() {
                    return Err(BuildError(format!(
                        "no trusted certificates found ({} errors reading the store)",
                        loaded.errors.len()
                    )));
                }
            }
            Roots::Pem(pem) => {
                for cert in CertificateDer::pem_slice_iter(pem) {
                    let cert = cert.map_err(|_| BuildError("bad PEM certificate".to_owned()))?;
                    store
                        .add(cert)
                        .map_err(|_| BuildError("certificate not usable".to_owned()))?;
                }
                if store.is_empty() {
                    return Err(BuildError("no certificate in the PEM".to_owned()));
                }
            }
        }
        // ring, not aws-lc-rs (design 6.1: aws-lc-rs is C++ and fights the build). rustls marks the ring provider as
        // lacking post-quantum key exchange; the Bot API does not need it.
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let config = rustls::ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .map_err(|_| BuildError("TLS versions refused".to_owned()))?
            .with_root_certificates(store)
            .with_no_client_auth();
        let builder = HttpsConnectorBuilder::new().with_tls_config(config);
        let https = if allow_plain_http {
            builder.https_or_http().enable_http1().build()
        } else {
            builder.https_only().enable_http1().build()
        };
        let client = Client::builder(TokioExecutor::new())
            .pool_idle_timeout(Duration::from_secs(5))
            .pool_timer(TokioTimer::new())
            .build(https);
        Ok(Self {
            client,
            base: base.trim_end_matches('/').to_owned(),
        })
    }

    fn uri(&self, path: &str) -> String {
        format!("{}{}", self.base, path)
    }
}

fn walk_for_tls(e: &(dyn StdError + 'static)) -> bool {
    let mut cur: Option<&(dyn StdError + 'static)> = Some(e);
    while let Some(err) = cur {
        if err.downcast_ref::<rustls::Error>().is_some() {
            return true;
        }
        // tokio-rustls wraps a handshake failure in an io::Error, which hyper-util wraps in another one
        if let Some(io) = err.downcast_ref::<std::io::Error>()
            && io.get_ref().is_some_and(|inner| walk_for_tls(inner))
        {
            return true;
        }
        cur = err.source();
    }
    false
}

fn classify(e: &hyper_util::client::legacy::Error) -> NetworkKind {
    if e.is_connect() {
        if walk_for_tls(e) {
            NetworkKind::Tls
        } else {
            NetworkKind::Connect
        }
    } else if walk_for_tls(e) {
        NetworkKind::Tls
    } else {
        NetworkKind::Closed
    }
}

/// Reads the body to the end, up to `MAX_REPLY`, each chunk within `idle`.
async fn read_body(mut body: Incoming, idle: Duration) -> Result<Vec<u8>, TransportError> {
    let mut out: Vec<u8> = Vec::new();
    loop {
        let frame = tokio::time::timeout(idle, body.frame())
            .await
            .map_err(|_| TransportError(NetworkKind::Timeout))?;
        match frame {
            None => return Ok(out),
            Some(Err(_)) => return Err(TransportError(NetworkKind::Closed)),
            Some(Ok(f)) => {
                if let Ok(data) = f.into_data() {
                    if out.len() + data.len() > MAX_REPLY {
                        return Err(TransportError(NetworkKind::Protocol));
                    }
                    out.extend_from_slice(&data);
                }
            }
        }
    }
}

impl Http for HyperHttp {
    fn post<'a>(&'a self, req: HttpRequest) -> Fut<'a, Result<HttpResponse, TransportError>> {
        Box::pin(async move {
            let progress = Progress::new();
            let request = hyper::Request::post(self.uri(&req.path))
                .header(hyper::header::CONTENT_TYPE, req.content_type.as_str())
                .body(ProgressBody {
                    data: Bytes::from(req.body),
                    progress: progress.clone(),
                })
                .map_err(|_| TransportError(NetworkKind::Protocol))?;
            let idle = req.timeout;
            // connect, send the body, wait for the first byte of the reply: each step must keep moving (see the module
            // documentation); then each chunk of the reply within `idle`
            let resp = tokio::select! {
                r = self.client.request(request) => {
                    r.map_err(|e| TransportError(classify(&e)))?
                }
                () = progress.stalled(idle) => return Err(TransportError(NetworkKind::Timeout)),
            };
            let status = resp.status().as_u16();
            let body = read_body(resp.into_body(), idle).await?;
            Ok(HttpResponse { status, body })
        })
    }

    fn download<'a>(
        &'a self,
        path: String,
        dest: &'a Path,
        idle: Duration,
    ) -> Fut<'a, Result<u16, DownloadError>> {
        Box::pin(async move {
            let request = hyper::Request::get(self.uri(&path))
                .body(ProgressBody {
                    data: Bytes::new(),
                    progress: Progress::new(),
                })
                .map_err(|_| DownloadError::Transport(TransportError(NetworkKind::Protocol)))?;
            let resp = tokio::time::timeout(idle, self.client.request(request))
                .await
                .map_err(|_| DownloadError::Transport(TransportError(NetworkKind::Timeout)))?
                .map_err(|e| DownloadError::Transport(TransportError(classify(&e))))?;
            let status = resp.status().as_u16();
            if status != 200 {
                return Ok(status);
            }
            let mut file =
                std::fs::File::create(dest).map_err(|e| DownloadError::Io(e.to_string()))?;
            let mut body = resp.into_body();
            loop {
                let frame = tokio::time::timeout(idle, body.frame())
                    .await
                    .map_err(|_| DownloadError::Transport(TransportError(NetworkKind::Timeout)))?;
                match frame {
                    None => break,
                    Some(Err(_)) => {
                        return Err(DownloadError::Transport(TransportError(
                            NetworkKind::Closed,
                        )));
                    }
                    Some(Ok(f)) => {
                        if let Ok(data) = f.into_data() {
                            // a blocking write of one chunk, as Python's `f.write` in the loop
                            file.write_all(&data)
                                .map_err(|e| DownloadError::Io(e.to_string()))?;
                        }
                    }
                }
            }
            file.flush().map_err(|e| DownloadError::Io(e.to_string()))?;
            Ok(status)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debug_of_a_request_never_shows_the_token_or_the_body() {
        let req = HttpRequest {
            path: "/bot123456:SECRET-token_xyz/sendMessage".into(),
            content_type: "application/json".into(),
            body: b"hello body".to_vec(),
            timeout: Duration::from_secs(30),
        };
        for text in [format!("{req:?}"), format!("{req:#?}")] {
            assert!(!text.contains("SECRET"), "{text}");
            assert!(!text.contains("123456"), "{text}");
            assert!(!text.contains("hello body"), "{text}");
            assert!(text.contains("/bot<token>/sendMessage"), "{text}");
            assert!(text.contains("10 bytes"), "{text}");
        }
        // other paths are shown as they are; a `bot` segment without a token shape is not touched
        assert_eq!(
            redact_path("/file/bot9:abc/photos/x.jpg"),
            "/file/bot<token>/photos/x.jpg"
        );
        assert_eq!(redact_path("/robots.txt"), "/robots.txt");
    }
}
