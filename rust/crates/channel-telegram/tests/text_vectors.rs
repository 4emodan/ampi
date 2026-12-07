//! `tests/vectors/text_render.json` (`text.markdown_to_html` with and without links, `text.split_markdown`):
//! every case, byte for byte, against the Python that generated them.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use channel_telegram::text::{CHUNK_LIMIT, markdown_to_html, split_markdown};
use serde_json::Value;

fn vectors() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../tests/vectors/text_render.json"
    );
    serde_json::from_slice(&std::fs::read(path).expect("text_render.json")).expect("valid json")
}

#[test]
fn text_render_vectors_match_python_byte_for_byte() {
    let doc = vectors();
    let cases = doc["cases"].as_array().expect("cases");
    assert!(cases.len() >= 89, "the vector file shrank: {}", cases.len());
    let (mut html, mut split) = (0, 0);
    let mut failures = Vec::new();
    for (n, case) in cases.iter().enumerate() {
        let input = &case["input"];
        let text = input["text"].as_str().expect("text");
        match input["fn"].as_str().expect("fn") {
            "markdown_to_html" => {
                let links = input["links"].as_bool().expect("links");
                let got = markdown_to_html(text, links).expect("markdown_to_html");
                if Some(got.as_str()) != case["output"].as_str() {
                    failures.push(format!("#{n} markdown_to_html(links={links}) {text:?}\n  got  {got:?}\n  want {:?}", case["output"]));
                }
                html += 1;
            }
            "split_markdown" => {
                let limit = input
                    .get("limit")
                    .and_then(Value::as_u64)
                    .map_or(CHUNK_LIMIT, |l| l as usize);
                let got = split_markdown(text, limit).expect("split_markdown");
                let want: Vec<String> = case["output"]
                    .as_array()
                    .expect("list")
                    .iter()
                    .map(|v| v.as_str().expect("str").to_owned())
                    .collect();
                if got != want {
                    failures.push(format!("#{n} split_markdown(limit={limit}) {text:.60?}\n  got  {got:?}\n  want {want:?}"));
                }
                split += 1;
            }
            other => panic!("unknown fn {other}"),
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} cases differ:\n{}",
        failures.len(),
        cases.len(),
        failures.join("\n")
    );
    eprintln!("text_render: {html} markdown_to_html + {split} split_markdown cases, all equal");
}
