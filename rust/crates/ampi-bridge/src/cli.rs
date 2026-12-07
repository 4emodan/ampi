//! The command line of `main.main` (`argparse`, prog `claude-assistant`): `--config CONFIG` (default `config.toml`),
//! `--log-level LOG_LEVEL` (default `INFO`), `--check`, `-h/--help`.
//!
//! The parts of `argparse` that are observable are kept: a unique prefix of a long option is accepted
//! (`--conf x`, `--ch`), `--config=x`, `--` ends the options, a value that looks like an option is "expected one
//! argument", an unknown option or a stray word is "unrecognized arguments", a prefix of two options is "ambiguous".
//! Errors print the usage and the message on stderr and exit with 2; `-h` prints the help on stdout and exits with 0.

/// The parsed arguments.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Args {
    /// `--config`.
    pub config: String,
    /// `--log-level`.
    pub log_level: String,
    /// `--check`.
    pub check: bool,
}

/// What the command line asked for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Parsed {
    /// Run.
    Run(Args),
    /// `-h`: print [`HELP`] on stdout, exit 0.
    Help,
    /// A usage error: print [`USAGE`] and `claude-assistant: error: {0}` on stderr, exit 2.
    Error(String),
}

/// `parser.format_usage()`.
pub const USAGE: &str = "usage: claude-assistant [-h] [--config CONFIG] [--log-level LOG_LEVEL]\n                        [--check]\n";

/// `parser.format_help()` (at the default width of 80 columns).
pub const HELP: &str = "usage: claude-assistant [-h] [--config CONFIG] [--log-level LOG_LEVEL]
                        [--check]

Entry point: `claude-assistant --config config.toml`.

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to config.toml
  --log-level LOG_LEVEL
  --check               validate config, bots and the claude CLI, then exit
";

const OPTIONS: [&str; 4] = ["-h", "--help", "--config", "--log-level"];
const FLAGS: [&str; 1] = ["--check"];

fn all_options() -> impl Iterator<Item = &'static str> {
    // argparse lists them in the order they were added: -h/--help, --config, --log-level, --check
    OPTIONS.iter().chain(FLAGS.iter()).copied()
}

fn canonical(opt: &str) -> &str {
    if opt == "-h" { "--help" } else { opt }
}

enum Kind {
    /// An option string and its explicit argument (`--config=x`).
    Option(&'static str, Option<String>),
    /// A word that is not an option (`A` in argparse).
    Positional,
    /// Looks like an option, is none (collected as unrecognized).
    Unknown,
    Ambiguous(String),
}

/// `ArgumentParser._parse_optional`.
fn classify(arg: &str) -> Kind {
    if arg.is_empty() || !arg.starts_with('-') {
        return Kind::Positional;
    }
    if let Some(o) = all_options().find(|o| *o == arg) {
        return Kind::Option(o, None);
    }
    if arg.len() == 1 {
        return Kind::Positional;
    }
    if let Some((opt, val)) = arg.split_once('=')
        && let Some(o) = all_options().find(|o| *o == opt)
    {
        return Kind::Option(o, Some(val.to_owned()));
    }
    let mut hits: Vec<(&'static str, Option<String>)> = Vec::new();
    if arg.starts_with("--") {
        let (prefix, explicit) = match arg.split_once('=') {
            Some((p, v)) => (p, Some(v.to_owned())),
            None => (arg, None),
        };
        for o in all_options() {
            if o.starts_with(prefix) {
                hits.push((o, explicit.clone()));
            }
        }
    } else {
        let short: String = arg.chars().take(2).collect();
        let rest: String = arg.chars().skip(2).collect();
        for o in all_options() {
            if o == short {
                hits.push((o, Some(rest.clone())));
            } else if o.starts_with(arg) {
                hits.push((o, None));
            }
        }
    }
    match hits.len() {
        0 => {}
        1 => {
            let (o, explicit) = hits.remove(0);
            return Kind::Option(o, explicit);
        }
        _ => {
            let names: Vec<&str> = hits.iter().map(|(o, _)| *o).collect();
            return Kind::Ambiguous(format!(
                "ambiguous option: {arg} could match {}",
                names.join(", ")
            ));
        }
    }
    // a negative number is a word; a string with a space is a word
    let negative = {
        let rest = &arg[1..];
        !rest.is_empty()
            && (rest.bytes().all(|b| b.is_ascii_digit())
                || rest.split_once('.').is_some_and(|(a, b)| {
                    a.bytes().all(|c| c.is_ascii_digit())
                        && !b.is_empty()
                        && b.bytes().all(|c| c.is_ascii_digit())
                }))
    };
    if negative || arg.contains(' ') {
        return Kind::Positional;
    }
    Kind::Unknown
}

/// Parses `argv` (without the program name).
#[must_use]
pub fn parse(argv: &[String]) -> Parsed {
    let mut args = Args {
        config: "config.toml".to_owned(),
        log_level: "INFO".to_owned(),
        check: false,
    };
    let mut extras: Vec<String> = Vec::new();
    let mut i = 0;
    let mut only_words = false;
    while let Some(arg) = argv.get(i) {
        i += 1;
        if only_words {
            extras.push(arg.clone());
            continue;
        }
        if arg == "--" {
            only_words = true;
            continue;
        }
        match classify(arg) {
            Kind::Positional => extras.push(arg.clone()),
            Kind::Unknown => extras.push(arg.clone()),
            Kind::Ambiguous(m) => return Parsed::Error(m),
            Kind::Option(opt, explicit) => match canonical(opt) {
                "--help" => return Parsed::Help,
                "--check" => {
                    if let Some(x) = explicit {
                        return Parsed::Error(format!(
                            "argument --check: ignored explicit argument {}",
                            watch_spec::py::repr(&x)
                        ));
                    }
                    args.check = true;
                }
                name => {
                    let value = match explicit {
                        Some(v) => v,
                        None => match argv.get(i) {
                            Some(next)
                                if !matches!(
                                    classify(next),
                                    Kind::Option(..) | Kind::Unknown | Kind::Ambiguous(_)
                                ) && next != "--" =>
                            {
                                i += 1;
                                next.clone()
                            }
                            _ => {
                                return Parsed::Error(format!(
                                    "argument {name}: expected one argument"
                                ));
                            }
                        },
                    };
                    if name == "--config" {
                        args.config = value;
                    } else {
                        args.log_level = value;
                    }
                }
            },
        }
    }
    if extras.is_empty() {
        Parsed::Run(args)
    } else {
        Parsed::Error(format!("unrecognized arguments: {}", extras.join(" ")))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(a: &[&str]) -> Parsed {
        parse(&a.iter().map(|s| (*s).to_owned()).collect::<Vec<_>>())
    }

    #[test]
    fn like_argparse() {
        assert_eq!(
            p(&[]),
            Parsed::Run(Args {
                config: "config.toml".into(),
                log_level: "INFO".into(),
                check: false
            })
        );
        assert!(
            matches!(p(&["--conf", "x", "--ch"]), Parsed::Run(a) if a.config == "x" && a.check)
        );
        assert!(matches!(p(&["--config=y"]), Parsed::Run(a) if a.config == "y"));
        assert_eq!(p(&["-h"]), Parsed::Help);
        assert_eq!(
            p(&["--c"]),
            Parsed::Error("ambiguous option: --c could match --config, --check".into())
        );
        assert_eq!(
            p(&["--config"]),
            Parsed::Error("argument --config: expected one argument".into())
        );
        assert_eq!(
            p(&["--config", "--check"]),
            Parsed::Error("argument --config: expected one argument".into())
        );
        assert_eq!(
            p(&["--check=x"]),
            Parsed::Error("argument --check: ignored explicit argument 'x'".into())
        );
        assert_eq!(
            p(&["stray", "--bogus"]),
            Parsed::Error("unrecognized arguments: stray --bogus".into())
        );
        assert!(matches!(p(&["--config", "-5"]), Parsed::Run(a) if a.config == "-5"));
    }
}
