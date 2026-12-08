//! Regex pre-flight (Q4): the Rust side of `scripts/regex-preflight.py`.
//!
//! Reads stdin: a line with the number of patterns, then that many patterns, then the test lines to the end;
//! every pattern and line is hex-encoded UTF-8, so no escaping is needed. Each pattern is compiled with `re.I`,
//! as `watch/triggers.py:_filter_lines` uses it, and searched in every line. Prints one line per pattern: `ERR`
//! and the Python exception type if it does not compile, else the spans (in characters, like Python), `-` for no
//! match, `!` for a search error, separated by spaces.

// A check tool fed only by its own script: bad input is a bug in the script, and a panic says so.
#![allow(clippy::expect_used, clippy::unwrap_used)]

use std::io::{self, BufRead, Write};

use pytext::pyre::{Flags, PyRegex};

fn unhex(s: &str) -> String {
    let bytes: Vec<u8> = (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).expect("hex"))
        .collect();
    String::from_utf8(bytes).expect("utf-8")
}

fn main() {
    let stdin = io::stdin();
    let mut lines = stdin.lock().lines().map(|l| l.expect("stdin"));
    let n: usize = lines.next().expect("count").trim().parse().expect("count");
    let patterns: Vec<String> = (0..n)
        .map(|_| unhex(lines.next().expect("pattern").trim()))
        .collect();
    let texts: Vec<String> = lines.map(|l| unhex(l.trim())).collect();
    let out = io::stdout();
    let mut out = out.lock();
    for p in &patterns {
        match PyRegex::new(p, Flags::I) {
            Err(e) => writeln!(out, "ERR {}", e.python_type().unwrap_or("?")).expect("stdout"),
            Ok(re) => {
                let spans: Vec<String> = texts
                    .iter()
                    .map(|t| match re.search(t) {
                        Ok(Some(m)) => format!("{}:{}", m.start(), m.end()),
                        Ok(None) => "-".to_owned(),
                        Err(_) => "!".to_owned(),
                    })
                    .collect();
                writeln!(out, "{}", spans.join(" ")).expect("stdout");
            }
        }
    }
}
