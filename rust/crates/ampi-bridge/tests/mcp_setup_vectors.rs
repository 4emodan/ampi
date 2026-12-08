//! Every case of `tests/vectors/claude_mcp_setup.json` (recorded from Python's `PermissionBroker.mcp_setup`) through
//! the Rust broker. The Rust server needs no interpreter arguments, so the one difference from the recorded text is
//! the `args` of the server: `[]` where Python had `-I -m assistant_bridge.permission_mcp` (design 11.3, B4). The
//! command is whatever binary path the caller gives; the vectors' `python` stands for it.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::path::{Path, PathBuf};
use std::sync::Arc;

use ampi_bridge::permissions::{AskOwner, PermissionBroker};
use channel::{ChannelError, Choice, ConvKey, Fut, MessageRef, PressId};
use serde_json::Value;

struct Nobody;

impl AskOwner for Nobody {
    fn owner(&self) -> ConvKey {
        ConvKey::from_native(1, 0)
    }
    fn same_chat(&self, a: &ConvKey, b: &ConvKey) -> bool {
        a.native().0 == b.native().0
    }
    fn send_choices<'a>(
        &'a self,
        _: &'a ConvKey,
        _: &'a str,
        _: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<MessageRef, ChannelError>> {
        Box::pin(async { Err(ChannelError::new(channel::ErrorKind::Other, "x", "unused")) })
    }
    fn edit<'a>(&'a self, _: &'a MessageRef, _: &'a str) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async { Ok(()) })
    }
    fn answer_press<'a>(&'a self, _: &'a PressId, _: Option<&'a str>) -> Fut<'a, ()> {
        Box::pin(async {})
    }
    fn record<'a>(&'a self, _: &'a str) -> Fut<'a, ()> {
        Box::pin(async {})
    }
}

const PYTHON_ARGS: &str = r#""args": ["-I", "-m", "assistant_bridge.permission_mcp"]"#;

#[test]
fn every_recorded_case() {
    let file =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../tests/vectors/claude_mcp_setup.json");
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(file).unwrap()).unwrap();
    let cases = doc["cases"].as_array().unwrap();
    assert!(cases.len() >= 10);
    for case in cases {
        let i = &case["input"];
        let broker = PermissionBroker::new(
            Arc::new(Nobody),
            PathBuf::from(i["socket"].as_str().unwrap()),
            None,
            i["timeout"].as_f64().unwrap(),
        );
        let (args, env) =
            broker.mcp_setup(i["token"].as_str().unwrap(), i["python"].as_str().unwrap());
        let want = &case["output"];
        let want_args: Vec<String> = want["args"]
            .as_array()
            .unwrap()
            .iter()
            .map(|a| a.as_str().unwrap().to_owned())
            .collect();
        assert_eq!(args.len(), 4, "{}", i["note"]);
        assert_eq!(args[0], want_args[0]);
        assert_eq!(
            args[1],
            want_args[1].replace(PYTHON_ARGS, r#""args": []"#),
            "{}",
            i["note"]
        );
        assert_eq!(&args[2..], &want_args[2..], "{}", i["note"]);
        let want_env = want["env"].as_object().unwrap();
        assert_eq!(env.len(), want_env.len());
        for (k, v) in env {
            assert_eq!(
                Some(v.as_str()),
                want_env[&k].as_str(),
                "{}: {k}",
                i["note"]
            );
        }
    }
}
