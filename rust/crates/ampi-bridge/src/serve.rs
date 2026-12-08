//! The bridge itself (`main.serve`, `main.py:131-267`): the store, the runner, a channel and a bot per profile, the
//! permission brokers, the supervision of the pollers and the shutdown (design S2, S10, 12, S17, 19.6).
//!
//! **The shutdown order** (S17): the signal (or a poller that ended) sets the stop; (1) the approvals relay is aborted, the pollers are
//! cancelled and awaited, so nothing new arrives; (2) every bot tells the owner about the batches that wait, cancels its runs and
//! awaits them (each child gets `stop`, then `on_exit`, then its `RunGuard` drops and withdraws the run's open
//! questions); (3) the brokers are told to stop and awaited (they close what is still open, with the channel still
//! working); (4) only then do the channels and the store go.
//!
//! **What is not here yet** (2e): the watcher engines and their control socket, the migration of old watchers, and
//! what hangs on them (`/watchers`, `/watcher`, the `wt:` buttons). [`MISSING_PARTS`] lists them;
//! the binary built with the `switchable` feature refuses to start while it is not empty.

use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::Arc;

use channel::{Cancel, Channel, ChannelError, Inbox, cancel_pair};
use channel_telegram::api::{Api, HyperHttp, Roots, TokioClock};
use channel_telegram::channel::{TelegramChannel, TelegramConfig};
use channel_telegram::ids::{TelegramColumns, bot_id_of_token};
use tokio::signal::unix::{SignalKind, signal};
use tokio::sync::oneshot;
use tokio::task::JoinSet;

use crate::bot::{Bot, DeviceQuiet, Extras, Relay, ToolsUse};
use crate::chatlog;
use crate::config::{Config, LoadEnv, Profile};
use crate::permissions::{ChannelOwner, PERMISSION_TIMEOUT, PermissionBroker};
use crate::registry::Registry;
use crate::runner::{Runner, clean_env};
use crate::service_client::ToolsHooks;
use crate::store::{ProfileOffsets, Store};
use crate::watchdb::WatchDb;

const LOG: &str = "assistant_bridge";

/// What the Rust bridge does not do yet. A build with the `switchable` feature refuses to run while this is not empty,
/// so that a half binary cannot be installed by mistake (design 3).
pub const MISSING_PARTS: &[&str] = &[
    "the commands /watchers and /watcher (2e)",
    "the wt: buttons (2e)",
    "watchers: engine, control socket, migration (2e)",
];

/// Why a `switchable` build must not start, if it must not.
#[must_use]
pub fn refusal(switchable: bool, missing: &[&str]) -> Option<String> {
    if !switchable || missing.is_empty() {
        return None;
    }
    Some(format!(
        "ampi-bridge: this build is not complete and cannot replace the Python bridge. Missing: {}",
        missing.join("; ")
    ))
}

/// `serve`; the exit status. The process was made undumpable first thing (`undumpable` says whether that worked).
#[must_use]
pub fn run(config: Config, env: &LoadEnv, undumpable: bool) -> ExitCode {
    if config.claude_settings.is_none() {
        log::warn!(
            target: LOG,
            "claude_settings is not set: Claude runs can read files outside their workspace (set claude_settings = \"/home/assistant/app/deploy/claude-settings.json\")"
        );
    }
    if !undumpable {
        log::warn!(
            target: LOG,
            "could not make the process non-dumpable; the bot token is visible in /proc to the same user"
        );
    }
    log::warn!(
        target: LOG,
        "this Rust bridge is not complete yet; missing: {}",
        MISSING_PARTS.join("; ")
    );
    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
    {
        Ok(r) => r,
        Err(e) => {
            eprintln!("cannot start the runtime: {e}");
            return ExitCode::from(1);
        }
    };
    match runtime.block_on(serve(config, env)) {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            log::error!(target: LOG, "{message}");
            ExitCode::from(1)
        }
    }
}

/// One profile's parts.
struct Profiled {
    bot: Arc<Bot>,
    channel: Arc<dyn Channel>,
    broker: Option<(Arc<PermissionBroker>, unix_rpc::server::Server)>,
}

#[allow(clippy::too_many_lines)]
async fn serve(config: Config, env: &LoadEnv) -> Result<(), String> {
    let store = Arc::new(
        Store::open(&config.db_path, Arc::new(TelegramColumns)).map_err(|e| e.to_string())?,
    );
    // (the watchers' tables live in the same file; Python's `WatchDB(path)` creates them)
    let wdb = Arc::new(
        WatchDb::open(&config.db_path, Arc::new(TelegramColumns)).map_err(|e| e.to_string())?,
    );
    // systemd: /run/claude-assistant
    let run_dir: PathBuf = match env.vars.get("RUNTIME_DIRECTORY").filter(|d| !d.is_empty()) {
        Some(d) => PathBuf::from(d),
        None => gettempdir()?,
    };
    let watchers_socket = run_dir.join("watchers.sock");
    // `os.environ["AMPI_WATCHERS_SOCKET"] = ...` (the `watchers` command in claude runs finds the bridge), then clean_env
    let secrets: Vec<&str> = config
        .profiles
        .iter()
        .map(|p| p.bot_token_env.as_str())
        .collect();
    let mut run_env = clean_env(std::env::vars_os(), &secrets);
    run_env.insert("AMPI_WATCHERS_SOCKET", watchers_socket.as_os_str());
    let registry = Arc::new(Registry::new());
    let hooks = ToolsHooks::new(
        Arc::clone(&registry),
        config
            .tools
            .approvals
            .then(|| PathBuf::from(&config.tools.socket)),
    );
    let runner = Arc::new(
        Runner::new(
            &config.claude_command,
            config.run_timeout_seconds as f64,
            usize::try_from(config.max_concurrent_runs).unwrap_or(usize::MAX),
            Some(run_env),
            config.claude_settings.as_deref().and_then(|p| p.to_str()),
        )
        .with_hooks(Arc::new(hooks)),
    );

    let http = Arc::new(
        HyperHttp::new(&config.telegram_api, &Roots::Native, false).map_err(|e| e.to_string())?,
    );
    let own_bot_ids: Vec<i64> = config
        .profiles
        .iter()
        .filter_map(|p| bot_id_of_token(&p.bot_token))
        .collect();
    let (poller_stop_handle, poller_stop) = cancel_pair();
    let python = social_python(env);
    if python.is_none() {
        let why = "AMPI_PYTHON is not set to an existing absolute path: the social tools have no interpreter (set Environment=AMPI_PYTHON=/home/assistant/app/.venv/bin/python in rust.conf)";
        if cfg!(feature = "switchable") {
            return Err(format!(
                "ampi-bridge: this build cannot replace the Python bridge: {why}"
            ));
        }
        log::warn!(target: LOG, "{why}; social mode will answer that it cannot run");
    }
    let mut parts: Vec<Profiled> = Vec::new();
    // `own_bots = sorted({...})`
    let mut own_bots = own_bot_ids.clone();
    own_bots.sort_unstable();
    own_bots.dedup();
    // Approval requests go to the first profile's owner chat (one relay, so no duplicates).
    let mut relay: Option<Arc<Relay>> = None;
    for (index, p) in config.profiles.iter().enumerate() {
        std::fs::create_dir_all(&p.workspace)
            .map_err(|e| format!("cannot create {}: {e}", p.workspace.display()))?;
        warn_dot_claude(&p.name, &p.workspace);
        let channel: Arc<dyn Channel> = Arc::new(TelegramChannel::new(
            &p.bot_token,
            &TelegramConfig {
                owner_ids: p.owner_ids.clone(),
                other_bot_ids: own_bot_ids.clone(),
            },
            Api::new(p.bot_token.clone(), http.clone(), Arc::new(TokioClock)),
            Arc::new(TokioClock),
            Arc::new(ProfileOffsets::new(Arc::clone(&store), p.name.clone())),
        ));
        // The permission broker: bound now, before any task runs (the socket is made with mode 0700).
        let mut broker = None;
        if p.ask_permissions {
            let workspace = p.workspace.clone();
            let owner_chat = p.owner_chat_id();
            let log_owner = ChannelOwner::new(Arc::clone(&channel), move |text| {
                chatlog::append(
                    &chatlog::conversation_dir(
                        &workspace,
                        &channel::ConvKey::from_native(owner_chat, 0),
                        None,
                        None,
                    ),
                    "Approvals",
                    text,
                    None,
                );
            });
            let b = PermissionBroker::new(
                Arc::new(log_owner),
                run_dir.join(format!("permission-{}.sock", p.name)),
                Some(config.tools.pkg_socket.clone()),
                PERMISSION_TIMEOUT,
            );
            let server = b
                .bind()
                .map_err(|e| format!("cannot bind {}: {e}", b.socket_path().display()))?;
            broker = Some((b, server));
        }
        let bot = Bot::new(
            p.clone(),
            Arc::clone(&channel),
            Arc::clone(&store),
            Arc::clone(&runner),
            broker.as_ref().map(|(b, _)| Arc::clone(b)),
        );
        // `main.py`: voice messages get Telegram's transcript through tg-reader; /info, /topic and device-quiet need the
        // tools socket, which is used only when `[tools] approvals` is on.
        if index == 0 && config.tools.approvals {
            let profiles = config.profiles.clone();
            let store = Arc::clone(&store);
            let wdb = Arc::clone(&wdb);
            relay = Some(Arc::new(Relay::new(
                PathBuf::from(&config.tools.socket),
                Some(Box::new(move || protected_chats(&profiles, &store, &wdb))),
                own_bots.clone(),
            )));
        }
        bot.wire(Extras {
            approvals: relay.clone().filter(|_| index == 0),
            tg_socket: Some(config.tools.tg_reader_socket.as_str())
                .filter(|s| !s.is_empty())
                .map(PathBuf::from),
            tools: config
                .tools
                .approvals
                .then(|| ToolsUse::new(Path::new(&config.tools.socket))),
            python: python.clone(),
            watchers_socket: Some(watchers_socket.clone()),
            quiet: config
                .tools
                .approvals
                .then(|| DeviceQuiet::new(PathBuf::from(&config.tools.socket))),
        });
        parts.push(Profiled {
            bot,
            channel,
            broker,
        });
    }

    // The signals, before anything runs.
    let mut term = signal(SignalKind::terminate()).map_err(|e| e.to_string())?;
    let mut int = signal(SignalKind::interrupt()).map_err(|e| e.to_string())?;

    let mut brokers: JoinSet<()> = JoinSet::new();
    let mut broker_stops: Vec<oneshot::Sender<()>> = Vec::new();
    let mut bots: Vec<Arc<Bot>> = Vec::new();
    let mut pollers: JoinSet<(String, Result<(), ChannelError>)> = JoinSet::new();
    for part in parts {
        if let Some((broker, server)) = part.broker {
            let (tx, rx) = oneshot::channel::<()>();
            broker_stops.push(tx);
            let name = part.bot.name().to_owned();
            brokers.spawn(async move {
                if let Err(e) = broker
                    .serve(server, async move {
                        let _ = rx.await;
                    })
                    .await
                {
                    log::error!(target: LOG, "[{name}] the permission socket failed: {e}");
                }
            });
        }
        let name = format!("poll-{}", part.bot.name());
        let inbox: Arc<dyn Inbox> = Arc::clone(&part.bot) as Arc<dyn Inbox>;
        let stop: Cancel = poller_stop.clone();
        let channel = Arc::clone(&part.channel);
        pollers.spawn(async move {
            let r = channel.run(inbox, stop).await;
            (name, r)
        });
        bots.push(part.bot);
    }
    let mut relay_task = relay
        .zip(bots.first().map(Arc::clone))
        .map(|(relay, bot)| tokio::spawn(relay.run_forever(bot)));
    log::info!(
        target: LOG,
        "running {} profile(s): {}",
        bots.len(),
        config
            .profiles
            .iter()
            .map(|p| p.name.as_str())
            .collect::<Vec<_>>()
            .join(", ")
    );

    // Until a signal, or any poller ends (then the whole bridge stops, with exit status 0 as Python does).
    tokio::select! {
        _ = term.recv() => {}
        _ = int.recv() => {}
        done = async {
            match relay_task.as_mut() {
                Some(task) => task.await,
                None => std::future::pending().await,
            }
        } => {
            // Python puts the relay task among the pollers (`main.py`): when it ends, so does the bridge.
            relay_task = None;
            match done {
                Ok(()) => log::info!(target: LOG, "approval relay ended"),
                Err(e) => log::error!(target: LOG, "approval relay failed: {e}"),
            }
        }
        done = pollers.join_next() => {
            match done {
                Some(Ok((name, Err(e)))) => log::error!(target: LOG, "poller {name} crashed\n{e}"),
                Some(Ok((name, Ok(())))) => log::info!(target: LOG, "poller {name} ended"),
                Some(Err(e)) => log::error!(target: LOG, "a poller failed: {e}"),
                None => {}
            }
        }
    }
    log::info!(target: LOG, "shutting down");
    // (1) the relay first (it sends through the channels and must not start a request once the pollers are going),
    // then the pollers
    if let Some(task) = relay_task {
        task.abort();
        let _ = task.await;
    }
    poller_stop_handle.cancel();
    while pollers.join_next().await.is_some() {}
    // (2) the runs
    let mut stopping: JoinSet<()> = JoinSet::new();
    for bot in &bots {
        let bot = Arc::clone(bot);
        stopping.spawn(async move { bot.shutdown().await });
    }
    while stopping.join_next().await.is_some() {}
    // (3) the brokers, with the channels still open
    for tx in broker_stops {
        let _ = tx.send(());
    }
    while brokers.join_next().await.is_some() {}
    // (4) the channels and the store go with the end of this function
    drop(bots);
    Ok(())
}

/// What runs the social MCP server, which stays Python (design S7 option B): `AMPI_PYTHON`, a deployment input (not a
/// config key), which must be an absolute path to a file that exists. There is no search of `PATH` and no default: the
/// unit's `PATH` starts with a directory that runs can write to, so a planted `python3` would become the server. Python
/// uses `sys.executable`, the root-owned venv.
fn social_python(env: &LoadEnv) -> Option<PathBuf> {
    env.vars
        .get("AMPI_PYTHON")
        .filter(|p| p.starts_with('/'))
        .map(PathBuf::from)
        .filter(|p| p.is_file())
}

/// `main.protected_chats`: chats the assistant reads itself, where a message from the owner's account would count as
/// the owner's own command: every profile's bot, its groups, and the chats its Telegram watchers follow. Incomplete
/// while a Telegram watcher has not learned its chat's id yet.
///
/// (2e adds the chats that the watchers v2's `telegram.new` triggers read. Until then the list fails closed: while the
/// watch database has the memory of any `telegram.new` trigger (a row whose state has a `peer_id`), it is reported
/// incomplete, because this bridge cannot tell which chats those read.)
fn protected_chats(profiles: &[Profile], store: &Store, wdb: &WatchDb) -> (Vec<i64>, bool) {
    let mut ids: Vec<i64> = Vec::new();
    let mut complete = !has_telegram_new_trigger(wdb);
    for p in profiles {
        ids.extend(bot_id_of_token(&p.bot_token));
        ids.extend(p.groups.iter().map(|g| g.chat_id));
        for w in p.watchers.iter().filter(|w| w.kind == "telegram") {
            let state = store.get_watch_state(&p.name, &w.name).ok().flatten();
            let peer = match &state {
                Some(pyjson::Value::Dict(d)) => match d.get(&pyjson::PyStr::from("peer_id")) {
                    Some(pyjson::Value::Int(n)) => n.to_i64(),
                    _ => None,
                },
                _ => None,
            };
            match peer {
                Some(id) => ids.push(id),
                None => complete = false,
            }
        }
    }
    ids.sort_unstable();
    ids.dedup();
    (ids, complete)
}

/// Whether the watch database remembers a `telegram.new` trigger: its state has a `peer_id` (`watch/triggers.py`: `last_id`
/// and `peer_id`). A database that cannot be read counts as yes (fail closed). A trigger that never ran leaves no row, so
/// it is not seen here; the watchers are 2e.
fn has_telegram_new_trigger(wdb: &WatchDb) -> bool {
    wdb.with_connection(|c| {
        let n: i64 = c.query_row(
            "SELECT COUNT(*) FROM wt_triggers WHERE state LIKE '%\"peer_id\"%'",
            [],
            |r| r.get(0),
        )?;
        Ok(n > 0)
    })
    .unwrap_or(true)
}

/// `[%s] %s is missing or not owned by root: Claude could give itself settings or hooks.`
fn warn_dot_claude(name: &str, workspace: &std::path::Path) {
    use std::os::unix::fs::MetadataExt;
    let dot = workspace.join(".claude");
    let ok = std::fs::metadata(&dot).is_ok_and(|m| m.is_dir() && m.uid() == 0);
    if !ok {
        log::warn!(
            target: LOG,
            "[{name}] {} is missing or not owned by root: Claude could give itself settings or hooks. Run deploy/install.sh as root.",
            dot.display()
        );
    }
}

/// `tempfile.gettempdir()`: the first of `$TMPDIR`, `$TEMP`, `$TMP`, `/tmp`, `/var/tmp`, `/usr/tmp` and the current
/// directory in which a file can be created (Python tries it with a file of its own and removes it).
///
/// # Errors
/// What Python's uncaught `FileNotFoundError` says, as the last line of its traceback.
fn gettempdir() -> Result<PathBuf, String> {
    let mut candidates: Vec<PathBuf> = ["TMPDIR", "TEMP", "TMP"]
        .iter()
        .filter_map(std::env::var_os)
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .collect();
    candidates.extend(["/tmp", "/var/tmp", "/usr/tmp"].map(PathBuf::from));
    candidates.extend(std::env::current_dir());
    first_writable(&candidates).ok_or_else(|| {
        let shown: Vec<String> = candidates
            .iter()
            .map(|c| format!("'{}'", c.display()))
            .collect();
        format!(
            "FileNotFoundError: [Errno 2] No usable temporary directory found in [{}]",
            shown.join(", ")
        )
    })
}

/// `os.path.abspath`: the working directory in front of a relative path, `.`, `..` and repeated or trailing slashes
/// gone (lexically).
fn abspath(dir: &Path) -> Option<PathBuf> {
    use std::os::unix::ffi::{OsStrExt, OsStringExt};
    let mut bytes = dir.as_os_str().as_bytes().to_vec();
    if bytes.first() != Some(&b'/') {
        let mut cwd = std::env::current_dir().ok()?.into_os_string().into_vec();
        cwd.push(b'/');
        cwd.extend(bytes);
        bytes = cwd;
    }
    Some(PathBuf::from(std::ffi::OsString::from_vec(
        crate::pathlib::normpath(&bytes),
    )))
}

fn first_writable(candidates: &[PathBuf]) -> Option<PathBuf> {
    use std::io::Write;
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.subsec_nanos());
    candidates.iter().find_map(|dir| {
        let dir = abspath(dir)?;
        let probe = dir.join(format!("tmp{}_{nanos:x}", std::process::id()));
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&probe)
            .ok()?;
        let ok = f.write_all(b"blat").is_ok();
        drop(f);
        let _ = std::fs::remove_file(&probe);
        ok.then_some(dir)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_temporary_directory_is_the_first_one_that_can_be_written() {
        let base = std::env::temp_dir().join(format!("ampi-gettemp-{}", std::process::id()));
        std::fs::create_dir_all(&base).unwrap_or_default();
        let good = base.join("good");
        std::fs::create_dir_all(&good).unwrap_or_default();
        let got = first_writable(&[base.join("missing"), good.clone(), base.clone()]);
        assert_eq!(got, Some(good));
        assert_eq!(first_writable(&[base.join("missing")]), None);
        // spelled with `..`, a trailing slash and a doubled one: as `os.path.abspath` has it
        let odd = PathBuf::from(format!("{}//good/../good/", base.display()));
        assert_eq!(first_writable(&[odd]), Some(base.join("good")));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    #[allow(clippy::const_is_empty)] // (true until 2d/2e port the last parts; then this test goes)
    fn a_switchable_build_refuses_while_parts_are_missing() {
        assert_eq!(refusal(false, MISSING_PARTS), None);
        assert_eq!(refusal(true, &[]), None);
        let why = refusal(true, &["a", "b"]).unwrap_or_default();
        assert!(why.contains("not complete") && why.ends_with("Missing: a; b"));
        assert!(!MISSING_PARTS.is_empty());
    }

    #[test]
    fn a_telegram_new_trigger_in_the_watch_database_makes_the_protect_list_incomplete() {
        let dir = std::env::temp_dir().join(format!("ampi-wt-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap_or_default();
        let wdb = WatchDb::open(&dir.join("b.db"), Arc::new(TelegramColumns)).unwrap();
        let add = |ident: &str, state: &str| {
            wdb.with_connection(|c| {
                c.execute(
                    "INSERT INTO wt_triggers VALUES ('p', 'w', ?, ?, 'now')",
                    [ident, state],
                )?;
                Ok(())
            })
            .unwrap();
        };
        assert!(!has_telegram_new_trigger(&wdb));
        add("a", r#"{"seen": ["x"]}"#);
        assert!(
            !has_telegram_new_trigger(&wdb),
            "other triggers do not count"
        );
        add("b", r#"{"last_id": 4, "peer_id": null}"#);
        assert!(has_telegram_new_trigger(&wdb));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
