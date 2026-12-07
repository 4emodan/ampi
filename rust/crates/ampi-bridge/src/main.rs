//! `ampi-bridge`: the Telegram bridge in Rust. Stage 2c so far: config, store and `--check`; the bridge itself
//! (runner, bot, sockets) is not ported yet.

use std::io::Write;
use std::process::ExitCode;
use std::sync::Arc;

use ampi_bridge::check::{self, VERSION_TIMEOUT};
use ampi_bridge::cli::{self, Parsed};
use ampi_bridge::config::{ConfigError, LoadEnv, load_config};
use ampi_bridge::{hardening, logging};
use channel_telegram::api::{HyperHttp, Roots, TokioClock};

/// `claude_runner.BILLING_ENV_VARS`.
const BILLING_ENV_VARS: [&str; 2] = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"];

fn main() -> ExitCode {
    // First thing, before the arguments, the config or the environment are looked at (design 8.1).
    let _ = hardening::make_undumpable();
    let argv: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    match cli::parse(&argv) {
        Parsed::Help => {
            let _ = std::io::stdout().write_all(cli::HELP.as_bytes());
            ExitCode::SUCCESS
        }
        Parsed::Error(message) => {
            let mut err = std::io::stderr();
            let _ = writeln!(err, "{}claude-assistant: error: {message}", cli::USAGE);
            ExitCode::from(2)
        }
        Parsed::Run(args) => {
            if !args.check {
                eprintln!(
                    "ampi-bridge: running the bridge is not ported yet (only --check is); use the Python bridge"
                );
                return ExitCode::from(1);
            }
            run_check(&args)
        }
    }
}

fn run_check(args: &cli::Args) -> ExitCode {
    let level = match logging::parse_level(&args.log_level) {
        Ok(l) => l,
        Err(message) => {
            eprintln!("ValueError: {message}");
            return ExitCode::from(1);
        }
    };
    logging::init(level);
    let env = match LoadEnv::process() {
        Ok(e) => e,
        Err(c) => {
            eprintln!("{c}");
            return ExitCode::from(1);
        }
    };
    let config = match load_config(&args.config, &env) {
        Ok(c) => c,
        Err(ConfigError::Invalid(message)) => {
            log::error!(target: "assistant_bridge", "config error: {message}");
            return ExitCode::from(2);
        }
        Err(ConfigError::Crash(c)) => {
            eprintln!("{c}");
            return ExitCode::from(1);
        }
    };
    for var in BILLING_ENV_VARS {
        if env.vars.get(var).is_some_and(|v| !v.is_empty()) {
            log::warn!(
                target: "assistant_bridge",
                "{var} is set; it will NOT be passed to claude (subscription login is used)"
            );
        }
    }
    let http = match HyperHttp::new(&config.telegram_api, &Roots::Native, false) {
        Ok(h) => Arc::new(h),
        Err(e) => {
            eprintln!("{e}");
            return ExitCode::from(1);
        }
    };
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(r) => r,
        Err(e) => {
            eprintln!("cannot start the runtime: {e}");
            return ExitCode::from(1);
        }
    };
    let mut stdout = std::io::stdout();
    let status = runtime.block_on(check::run(
        &config,
        &mut stdout,
        http,
        Arc::new(TokioClock),
        VERSION_TIMEOUT,
    ));
    match status {
        Ok(code) => ExitCode::from(u8::try_from(code).unwrap_or(1)),
        Err(c) => {
            eprintln!("{c}");
            ExitCode::from(1)
        }
    }
}
