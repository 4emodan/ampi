//! `ampi-dash`: started by `ampi-dash.socket` only (fd 3), asks the tools daemon over its Unix socket.

#[cfg(target_os = "linux")]
fn main() -> std::process::ExitCode {
    use std::path::PathBuf;
    use std::process::ExitCode;
    use std::sync::Arc;

    use ampi_dash::{app::App, logger, server};

    logger::init();
    // Before any runtime or thread exists: adopting the socket edits the environment.
    let listener = match unix_rpc::activation::listener() {
        Ok(l) => l,
        Err(e) => {
            log::error!("started by ampi-dash.socket only: {e}");
            return ExitCode::FAILURE;
        }
    };
    let url = std::env::var("AMPI_DASH_URL").unwrap_or_default();
    let socket = std::env::var_os("AMPI_TOOLS_SOCKET").map_or_else(
        || PathBuf::from("/run/ampi-tools/tools.sock"),
        PathBuf::from,
    );
    let app = match App::new(&url, socket) {
        Ok(a) => Arc::new(a),
        Err(e) => {
            log::error!("{e}");
            return ExitCode::FAILURE;
        }
    };
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(r) => r,
        Err(e) => {
            log::error!("runtime: {e}");
            return ExitCode::FAILURE;
        }
    };
    let result = runtime.block_on(async move {
        let listener = unix_rpc::activation::into_tokio(listener).map_err(|e| e.to_string())?;
        log::info!("serving");
        server::serve(listener, app)
            .await
            .map_err(|e| e.to_string())
    });
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            log::error!("{e}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn main() -> std::process::ExitCode {
    eprintln!("ampi-dash runs on Linux only (systemd socket activation).");
    std::process::ExitCode::FAILURE
}
