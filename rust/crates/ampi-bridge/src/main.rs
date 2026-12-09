//! `ampi-bridge`: the Telegram bridge in Rust. Stage 2v: `--check`, and the bridge itself for the vertical slice
//! (config, store, a channel and a bot per profile, the runner, the permission broker; see `serve`). What is not
//! ported yet is listed in `serve::MISSING_PARTS`; a build with the `switchable` feature refuses to start with it.

use std::io::Write;
use std::process::ExitCode;
use std::sync::Arc;

use ampi_bridge::check::{self, VERSION_TIMEOUT};
use ampi_bridge::cli::{self, Parsed};
use ampi_bridge::config::Config;
use ampi_bridge::config::{ConfigError, LoadEnv, load_config};
use ampi_bridge::{hardening, logging, serve};
use channel_telegram::api::{HyperHttp, Roots, TokioClock};

/// `claude_runner.BILLING_ENV_VARS`.
const BILLING_ENV_VARS: [&str; 2] = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"];

fn main() -> ExitCode {
    // First thing, before the arguments, the config or the environment are looked at (design 8.1).
    let undumpable = hardening::make_undumpable();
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
            if !args.check
                && let Some(why) =
                    serve::refusal(cfg!(feature = "switchable"), serve::MISSING_PARTS)
            {
                eprintln!("{why}");
                return ExitCode::from(1);
            }
            let (config, env) = match prepare(&args) {
                Ok(v) => v,
                Err(code) => return code,
            };
            if args.check {
                run_check(&config)
            } else {
                serve::run(config, &env, undumpable)
            }
        }
    }
}

/// `main.main` up to the choice between `--check` and `serve`: logging, the config, the billing warnings.
fn prepare(args: &cli::Args) -> Result<(Config, LoadEnv), ExitCode> {
    let level = match logging::parse_level(&args.log_level) {
        Ok(l) => l,
        Err(message) => {
            eprintln!("ValueError: {message}");
            return Err(ExitCode::from(1));
        }
    };
    logging::init(level);
    let env = match LoadEnv::process() {
        Ok(e) => e,
        Err(c) => {
            eprintln!("{c}");
            return Err(ExitCode::from(1));
        }
    };
    let config = match load_config(&args.config, &env) {
        Ok(c) => c,
        Err(ConfigError::Invalid(message)) => {
            log::error!(target: "assistant_bridge", "config error: {message}");
            return Err(ExitCode::from(2));
        }
        Err(ConfigError::Crash(c)) => {
            eprintln!("{c}");
            return Err(ExitCode::from(1));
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
    Ok((config, env))
}

fn run_check(config: &Config) -> ExitCode {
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
        config,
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
