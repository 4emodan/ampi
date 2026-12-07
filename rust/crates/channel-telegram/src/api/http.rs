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
//! * Timeouts: a request has one deadline from connect to the last byte of the reply. httpx's `timeout=` is per
//!   operation (connect, each read, each write), so a very slow 300 s upload could outlast it there; here it is
//!   the whole. A download's `timeout` is per chunk (idle), as in httpx.

use std::error::Error as StdError;
use std::io::Write;
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use channel::Fut;
use http_body_util::{BodyExt, Full};
use hyper::body::{Bytes, Incoming};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::{TokioExecutor, TokioTimer};
use rustls::pki_types::CertificateDer;
use rustls::pki_types::pem::PemObject;

use super::error::NetworkKind;

/// A POST of a finished body.
#[derive(Clone, Debug)]
pub struct HttpRequest {
    /// The path after the base URL, `/bot<token>/<method>` (it holds the token: never log it).
    pub path: String,
    /// `Content-Type`.
    pub content_type: String,
    /// The body.
    pub body: Vec<u8>,
    /// The deadline.
    pub timeout: Duration,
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
    client: Client<HttpsConnector<HttpConnector>, Full<Bytes>>,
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
            let request = hyper::Request::post(self.uri(&req.path))
                .header(hyper::header::CONTENT_TYPE, req.content_type.as_str())
                .body(Full::new(Bytes::from(req.body)))
                .map_err(|_| TransportError(NetworkKind::Protocol))?;
            let deadline = req.timeout;
            let work = async {
                let resp = self
                    .client
                    .request(request)
                    .await
                    .map_err(|e| TransportError(classify(&e)))?;
                let status = resp.status().as_u16();
                let body = read_body(resp.into_body(), deadline).await?;
                Ok(HttpResponse { status, body })
            };
            tokio::time::timeout(deadline, work)
                .await
                .unwrap_or(Err(TransportError(NetworkKind::Timeout)))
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
                .body(Full::new(Bytes::new()))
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
