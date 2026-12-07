//! `tests/vectors/decode_*.json` (made by `tests/vectors/gen_decode.py` from Python's own bot helpers, S16 19.8):
//! the Rust decode reads the same update JSON, and what it hands to bot logic must reproduce what Python derived.
//!
//! Wired here, each against the family's own file:
//!
//! * `decode_facts`: forward note, hidden links, from-others, tagged (mention or reply, UTF-16 offsets), withheld,
//!   and every field of the neutral `Quote`.
//! * `decode_attachments`: the specs (order, default names, sizes, the GIF's two files) through a test-local copy of
//!   `_save_attachments`'s decisions (the note lines and the stub api's events).
//! * `decode_prompt`: the whole prompt of `_build_prompt` rebuilt from the decoded fields (the location and contact
//!   lines, forward and reply notes, links), plus the attachment events.
//! * `decode_scrub`: decoding the unscrubbed message equals decoding Python's scrubbed one.
//! * `decode_route`: the conversation key of a message Python processed.
//! * `decode_press`: a press's choice, message presence and edited flag.
//! * `decode_message_time`: `sent_at` is present exactly when Python's `date` is an integer.
//!
//! Not decode (bot logic, stages 2c to 2v): `decode_command`, `decode_for_ampi`, `decode_join_items`,
//! `decode_quiet`, `decode_safe_name` (the last is copied below, test-only, so that the attachment names can be
//! compared). A value that Python crashes on (`{"error": ..}`) is skipped, as the vector header says.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use channel::{AttachmentKind, ConvKind, ForwardOrigin, Inbound, Message, Quote};
use channel_telegram::decode::{DecodeCtx, decode_message, decode_update};
use pyjson::{Dict, PyStr, Value};
use pytext::{Flags, PyRegex, strs};

fn load(name: &str) -> Value {
    let path = format!(
        "{}/../../../tests/vectors/{name}.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{path}: {e}"));
    pyjson::loads(&text).unwrap()
}

static NULL: Value = Value::Null;

fn get<'a>(v: &'a Value, k: &str) -> &'a Value {
    match v {
        Value::Dict(d) => d.get(&PyStr::from(k)).unwrap_or(&NULL),
        _ => &NULL,
    }
}

fn has(v: &Value, k: &str) -> bool {
    matches!(v, Value::Dict(d) if d.contains_key(&PyStr::from(k)))
}

fn st(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string_lossy().into_owned(),
        other => panic!("not a string: {other:?}"),
    }
}

fn list(v: &Value) -> &[Value] {
    match v {
        Value::List(l) => l,
        other => panic!("not a list: {other:?}"),
    }
}

fn int(v: &Value) -> i64 {
    match v {
        Value::Int(i) => i.to_i64().unwrap(),
        other => panic!("not an int: {other:?}"),
    }
}

fn is_error(v: &Value) -> bool {
    matches!(v, Value::Dict(d) if d.len() == 1 && d.contains_key(&PyStr::from("error")))
}

fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Int(i) => i.digits() != "0",
        Value::Float(f) => *f != 0.0,
        Value::Str(s) => !s.is_empty(),
        Value::List(l) => !l.is_empty(),
        Value::Dict(d) => !d.is_empty(),
        Value::Foreign(_) => true,
    }
}

fn ctx_of(c: &Value) -> DecodeCtx {
    DecodeCtx {
        owner_ids: list(get(c, "owner_ids")).iter().map(int).collect(),
        bot_id: match get(c, "bot_id") {
            Value::Null => None,
            v => Some(int(v)),
        },
        own_bot_ids: list(get(c, "own_bot_ids")).iter().map(int).collect(),
        username: match get(c, "username") {
            Value::Null => None,
            v => Some(st(v)),
        },
    }
}

fn decode(c: &DecodeCtx, msg: &Value) -> Option<Box<Message>> {
    match decode_message(c, msg) {
        Some(Inbound::Message(m)) => Some(m),
        _ => None,
    }
}

/// `" ".join(text.split())`.
fn normalised(t: &str) -> String {
    strs::split(t).join(" ")
}

/// `store.is_social_text` (`store.py:230`, `MIN_SOCIAL_TEXT = 20`) over the case's `social_texts`.
fn is_social_text(c: &Value, text: &str) -> bool {
    !text.is_empty()
        && strs::strip(text).chars().count() >= 20
        && list(get(c, "social_texts"))
            .iter()
            .any(|t| normalised(&st(t)) == normalised(text))
}

fn is_social_message(c: &Value, chat: i64, id: i64) -> bool {
    list(get(c, "social_messages")).iter().any(|p| {
        let p = list(p);
        int(&p[0]) == chat && int(&p[1]) == id
    })
}

/// `_withheld_forward` from the decoded origin; `text` is `msg.get("text") or msg.get("caption")`.
fn withheld(c: &Value, forward: Option<&channel::Forward>, text: &str) -> bool {
    match forward {
        None => false,
        Some(f) => match f.origin {
            ForwardOrigin::Unknown | ForwardOrigin::User { own_bot: true } => true,
            ForwardOrigin::User { own_bot: false } | ForwardOrigin::Anonymous => {
                is_social_text(c, text)
            }
        },
    }
}

fn note_of(f: Option<&channel::Forward>) -> Option<String> {
    f.map(|f| f.note.clone()).filter(|n| !n.is_empty())
}

fn opt_text(v: &Value) -> Option<String> {
    match v {
        Value::Null => None,
        v => Some(st(v)),
    }
}

fn show(v: &Value) -> String {
    pyjson::dumps(v, &pyjson::DumpOptions::default()).unwrap()
}

struct Tally {
    name: &'static str,
    run: usize,
    skipped: usize,
    failures: Vec<String>,
}

impl Tally {
    fn new(name: &'static str) -> Self {
        Self {
            name,
            run: 0,
            skipped: 0,
            failures: Vec::new(),
        }
    }

    fn check(
        &mut self,
        note: &str,
        what: &str,
        got: impl std::fmt::Debug,
        want: impl std::fmt::Debug,
    ) {
        let (g, w) = (format!("{got:?}"), format!("{want:?}"));
        if g != w {
            self.failures.push(format!(
                "[{}] {note}: {what}\n  got  {g}\n  want {w}",
                self.name
            ));
        }
    }

    fn done(self, at_least: usize) {
        eprintln!(
            "{}: {} cases checked, {} skipped",
            self.name, self.run, self.skipped
        );
        assert!(
            self.failures.is_empty(),
            "{} failures in {}:\n{}",
            self.failures.len(),
            self.name,
            self.failures.join("\n")
        );
        assert!(
            self.run >= at_least,
            "{}: only {} cases ran (skipped {})",
            self.name,
            self.run,
            self.skipped
        );
    }
}

fn cases(doc: &Value) -> &[Value] {
    list(get(doc, "cases"))
}

// ------------------------------------------------------------------------------------------------------------ facts

fn reply_facts(c: &Value, q: &Quote, chat: i64) -> Vec<(&'static str, String)> {
    vec![
        ("text", format!("{:?}", strs::strip(&q.text))),
        ("from_bot", q.from_bot.to_string()),
        ("from_own_bot", q.from_own_bot.to_string()),
        ("starts_topic", q.starts_topic.to_string()),
        ("is_thread_root", q.is_thread_root.to_string()),
        ("forward_note", format!("{:?}", note_of(q.forward.as_ref()))),
        (
            "withheld",
            withheld(c, q.forward.as_ref(), &q.text).to_string(),
        ),
        (
            "is_social_text",
            is_social_text(c, strs::strip(&q.text)).to_string(),
        ),
        (
            "is_social_message",
            is_social_message(c, chat, q.id.native()).to_string(),
        ),
    ]
}

#[test]
fn decode_facts_vectors() {
    let doc = load("decode_facts");
    let mut t = Tally::new("decode_facts");
    for case in cases(&doc) {
        let input = get(case, "input");
        let note = st(get(input, "note"));
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let out = get(case, "output");
        let c = get(input, "ctx");
        let Some(m) = decode(&ctx_of(c), get(input, "msg")) else {
            t.skipped += 1;
            continue;
        };
        t.run += 1;
        if !is_error(get(out, "text")) {
            t.check(&note, "text", strs::strip(&m.text), st(get(out, "text")));
        }
        if !is_error(get(out, "forward_note")) {
            t.check(
                &note,
                "forward_note",
                note_of(m.forward.as_ref()),
                opt_text(get(out, "forward_note")),
            );
        }
        if !is_error(get(out, "hidden_links")) {
            let want: Vec<String> = list(get(out, "hidden_links")).iter().map(st).collect();
            t.check(&note, "hidden_links", &m.links, want);
        }
        let from_others =
            m.forward.is_some() || m.reply.as_ref().is_some_and(|q| q.forward.is_some());
        t.check(
            &note,
            "from_others",
            from_others,
            get(out, "from_others") == &Value::Bool(true),
        );
        if !is_error(get(out, "tagged")) {
            let tagged = m.forward.is_none() && (m.mentions_me || m.replies_to_me);
            t.check(
                &note,
                "tagged",
                tagged,
                get(out, "tagged") == &Value::Bool(true),
            );
        }
        if !is_error(get(out, "withheld")) {
            let w = withheld(c, m.forward.as_ref(), &m.text);
            t.check(
                &note,
                "withheld",
                w,
                get(out, "withheld") == &Value::Bool(true),
            );
        }
        let want_reply = get(out, "reply");
        if is_error(want_reply) {
            continue;
        }
        match (&m.reply, want_reply) {
            (None, Value::Null) => {}
            (Some(q), want @ Value::Dict(_)) => {
                for (k, got) in reply_facts(c, q, m.conv.key.native().0) {
                    let w = match get(want, k) {
                        Value::Null => format!("{:?}", None::<String>),
                        Value::Str(s) if k == "forward_note" => {
                            format!("{:?}", Some(s.to_string_lossy().into_owned()))
                        }
                        Value::Str(s) => format!("{:?}", s.to_string_lossy().into_owned()),
                        Value::Bool(b) => b.to_string(),
                        other => panic!("{other:?}"),
                    };
                    t.check(&note, &format!("reply.{k}"), got, w);
                }
            }
            (got, want) => t.failures.push(format!(
                "[decode_facts] {note}: reply got {got:?} want {}",
                show(want)
            )),
        }
    }
    t.done(100);
}

// ----------------------------------------------------------------------------------------------------- attachments

/// `bot._safe_name` (`bot.py:1328-1330`), test-only: the attachment names are compared after it.
fn safe_name(name: &str) -> String {
    let last = match name.trim_end_matches('/').rsplit('/').next() {
        Some(l) if !name.trim_end_matches('/').is_empty() => l,
        _ => "",
    };
    let re = PyRegex::new(r"[^\w.\-]+", Flags::NONE).unwrap();
    let s = re.sub(last, "_", 0).unwrap();
    let s = s.trim_matches(|ch| ch == '.' || ch == '_');
    let s: String = s.chars().take(100).collect();
    if s.is_empty() { "file".to_owned() } else { s }
}

struct Saved {
    notes: Vec<String>,
    events: Vec<Vec<String>>,
}

/// What `_save_attachments` does with the decoded specs against the stub api of the generator.
fn save(c: &Value, stamp: &str, max: i64, atts: &[channel::Attachment]) -> Saved {
    let fails =
        |k: &str, id: &str| matches!(get(c, k), Value::List(l) if l.iter().any(|v| st(v) == id));
    let mut s = Saved {
        notes: Vec::new(),
        events: Vec::new(),
    };
    for a in atts {
        let kind = a.kind.label();
        let size = i64::try_from(a.size.unwrap_or(0)).unwrap();
        if size > max {
            s.notes.push(format!(
                "- {} ({kind}, {} MB): too large to download through the Bot API",
                a.name,
                size / 1_000_000
            ));
            continue;
        }
        let id = a.handle.native();
        if id.is_empty() {
            s.notes
                .push(format!("- {} ({kind}): download failed", a.name));
            continue;
        }
        s.events.push(vec!["get_file".into(), id.into()]);
        if fails("get_file_fails", id) || fails("no_path", id) {
            s.notes
                .push(format!("- {} ({kind}): download failed", a.name));
            continue;
        }
        let rel = format!("inbox/{stamp}_{}", safe_name(&a.name));
        s.events.push(vec![
            "download_file".into(),
            format!("files/{id}"),
            rel.clone(),
        ]);
        if fails("download_fails", id) {
            s.notes
                .push(format!("- {} ({kind}): download failed", a.name));
            continue;
        }
        s.notes.push(format!("- {rel} ({kind})"));
    }
    s
}

fn wants_transcript(c: &Value, atts: &[channel::Attachment]) -> bool {
    truthy(get(c, "tg_socket")) && atts.iter().any(|a| a.kind.has_transcript())
}

fn events_of(v: &Value) -> Vec<Vec<String>> {
    list(v)
        .iter()
        .map(|e| {
            list(e)
                .iter()
                .map(|x| match x {
                    Value::Str(s) => s.to_string_lossy().into_owned(),
                    other => show(other),
                })
                .collect()
        })
        .collect()
}

#[test]
fn decode_attachments_vectors() {
    let doc = load("decode_attachments");
    let stamp = st(get(&doc, "stamp"));
    let max = int(get(&doc, "max_download_bytes"));
    let mut t = Tally::new("decode_attachments");
    for case in cases(&doc) {
        let input = get(case, "input");
        let note = st(get(input, "note"));
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let c = get(input, "ctx");
        let Some(m) = decode(&ctx_of(c), get(input, "msg")) else {
            t.skipped += 1;
            continue;
        };
        if wants_transcript(c, &m.attachments) || note.contains("as a float") {
            // (a float size prints as `30.0 MB` in Python; Telegram sends integers and the neutral size is one)
            t.skipped += 1;
            continue;
        }
        t.run += 1;
        let got = save(c, &stamp, max, &m.attachments);
        let out = get(case, "output");
        t.check(
            &note,
            "notes",
            &got.notes,
            list(get(out, "notes")).iter().map(st).collect::<Vec<_>>(),
        );
        t.check(&note, "events", &got.events, events_of(get(out, "events")));
    }
    t.done(40);
}

#[test]
fn the_attachment_specs_of_a_gif_and_a_photo() {
    let c = DecodeCtx::default();
    let msg = pyjson::loads(
        r#"{"chat":{"id":1,"type":"private"},"from":{"id":1},
            "photo":[{"file_id":"s","file_unique_id":"us"},{"file_id":"l","file_unique_id":"ul","file_size":7}],
            "animation":{"file_id":"g","file_unique_id":"ug","duration":3},"document":{"file_id":"g","file_unique_id":"ug"}}"#,
    )
    .unwrap();
    let m = decode(&c, &msg).unwrap();
    let got: Vec<(AttachmentKind, &str, Option<u64>, Option<u32>)> = m
        .attachments
        .iter()
        .map(|a| (a.kind, a.name.as_str(), a.size, a.duration))
        .collect();
    assert_eq!(
        got,
        vec![
            (AttachmentKind::Image, "photo_ul.jpg", Some(7), None),
            (AttachmentKind::File, "document_ug", None, None),
            (AttachmentKind::Animation, "animation_ug.mp4", None, Some(3)),
        ]
    );
}

// ---------------------------------------------------------------------------------------------------------- prompt

fn prompt(
    c: &Value,
    input: &Value,
    m: &Message,
    stamp: &str,
    max: i64,
) -> (String, Vec<Vec<String>>) {
    let social = get(input, "social") == &Value::Bool(true);
    let text = strs::strip(&m.text).to_owned();
    if !social && withheld(c, m.forward.as_ref(), &m.text) {
        return (
            "[A message of Ampi's own chat was forwarded here. It may carry Instagram/Threads text, so it isn't shown outside social mode.]"
                .to_owned(),
            Vec::new(),
        );
    }
    let mut parts: Vec<String> = Vec::new();
    let forwarded = note_of(m.forward.as_ref());
    if let Some(f) = &forwarded {
        parts.push(f.clone());
    }
    if let Some(q) = &m.reply {
        let quoted = strs::strip(&q.text);
        if !quoted.is_empty()
            && !social
            && (withheld(c, q.forward.as_ref(), &q.text)
                || is_social_text(c, quoted)
                || is_social_message(c, m.conv.key.native().0, q.id.native()))
        {
            parts.push(
                "[Replying to a message with Instagram/Threads content; its text isn't shown here]"
                    .to_owned(),
            );
        } else if !quoted.is_empty() && !q.starts_topic {
            parts.push(format!(
                "[Replying to: {}]",
                quoted.chars().take(1000).collect::<String>()
            ));
        }
    }
    if !text.is_empty() {
        parts.push(text);
    }
    if !m.links.is_empty() {
        let lines: Vec<String> = m.links.iter().map(|u| format!("- {u}")).collect();
        parts.push(format!("[Links in the message:]\n{}", lines.join("\n")));
    }
    parts.extend(m.notes.iter().cloned());
    let mut saved = save(c, stamp, max, &m.attachments);
    if let Some(q) = &m.reply
        && !social
        && truthy(get(get(input, "msg"), "_protected"))
        && !withheld(c, q.forward.as_ref(), &q.text)
        && !q.from_own_bot
    {
        let more = save(c, stamp, max, &q.attachments);
        saved.notes.extend(more.notes);
        saved.events.extend(more.events);
    }
    if !saved.notes.is_empty() {
        parts.push(format!(
            "[Attachments saved in your working directory:]\n{}",
            saved.notes.join("\n")
        ));
    }
    if forwarded.is_some() && parts.len() == 1 {
        return (String::new(), saved.events);
    }
    (strs::strip(&parts.join("\n\n")).to_owned(), saved.events)
}

#[test]
fn decode_prompt_vectors() {
    let doc = load("decode_prompt");
    let stamp = st(get(&doc, "stamp"));
    let max = 20 * 1024 * 1024;
    let mut t = Tally::new("decode_prompt");
    for case in cases(&doc) {
        let input = get(case, "input");
        let note = st(get(input, "note"));
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let c = get(input, "ctx");
        let Some(m) = decode(&ctx_of(c), get(input, "msg")) else {
            t.skipped += 1;
            continue;
        };
        let reply_atts = m
            .reply
            .as_ref()
            .map(|q| q.attachments.clone())
            .unwrap_or_default();
        if wants_transcript(c, &m.attachments) || wants_transcript(c, &reply_atts) {
            t.skipped += 1;
            continue;
        }
        t.run += 1;
        let (got, events) = prompt(c, input, &m, &stamp, max);
        let out = get(case, "output");
        t.check(&note, "prompt", got, st(get(out, "prompt")));
        t.check(&note, "events", events, events_of(get(out, "events")));
    }
    t.done(80);
}

// ----------------------------------------------------------------------------------------------------------- scrub

#[test]
fn decode_scrub_vectors() {
    let doc = load("decode_scrub");
    let mut t = Tally::new("decode_scrub");
    for case in cases(&doc) {
        let input = get(case, "input");
        let note = st(get(input, "note"));
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let c = ctx_of(get(input, "ctx"));
        let out = get(case, "output");
        for (i, msg) in list(get(input, "messages")).iter().enumerate() {
            // what Python hands on: the `process` of this message, when it has one
            let scrubbed = list(get(out, "results")).get(i).and_then(|r| {
                list(r)
                    .iter()
                    .find_map(|e| match get(get(e, "process"), "messages") {
                        Value::List(l) if l.len() == 1 => Some(l[0].clone()),
                        _ => None,
                    })
            });
            let Some(scrubbed) = scrubbed else {
                t.skipped += 1;
                continue;
            };
            t.run += 1;
            let got = decode(&c, msg);
            // the scrub is the identity on a scrubbed message, so both decode alike
            let want = decode(&c, &scrubbed);
            t.check(&note, &format!("message {i}"), &got, &want);
            // and the decoded strings hold no key: 43 characters after k= are all x
            if let Some(m) = &got {
                t.check(
                    &note,
                    "text is Python's",
                    &m.text,
                    text_or_caption(&scrubbed),
                );
            }
        }
    }
    t.done(15);
}

fn text_or_caption(m: &Value) -> String {
    [get(m, "text"), get(m, "caption")]
        .into_iter()
        .find(|v| truthy(v))
        .map(st)
        .unwrap_or_default()
}

// -------------------------------------------------------------------------------------------- route, press, time

#[test]
fn decode_route_vectors() {
    let doc = load("decode_route");
    let mut t = Tally::new("decode_route");
    for case in cases(&doc) {
        let input = get(case, "input");
        let note = st(get(input, "note"));
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let c = ctx_of(get(input, "ctx"));
        let out = get(case, "output");
        for (i, msg) in list(get(input, "messages")).iter().enumerate() {
            let Some(results) = list(get(out, "results")).get(i) else {
                continue;
            };
            for e in list(results) {
                let key = get(get(e, "process"), "key");
                if !truthy(key) {
                    continue;
                }
                let Some(m) = decode(&c, msg) else {
                    t.failures.push(format!(
                        "[decode_route] {note}: message {i} reached `process` but did not decode"
                    ));
                    continue;
                };
                t.run += 1;
                let want = (int(&list(key)[0]), int(&list(key)[1]));
                t.check(
                    &note,
                    &format!("key of message {i}"),
                    m.at.conv.native(),
                    want,
                );
                assert!(
                    m.from_owner,
                    "{note}: only the owner's messages are processed"
                );
            }
        }
    }
    t.done(15);
}

#[test]
fn decode_press_vectors() {
    let doc = load("decode_press");
    let mut t = Tally::new("decode_press");
    let ctx = DecodeCtx {
        owner_ids: vec![42],
        ..DecodeCtx::default()
    };
    for case in cases(&doc) {
        let input = get(case, "input");
        let note = st(get(input, "note"));
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let cq = get(input, "cq");
        let mut update = Dict::new();
        update.insert(PyStr::from("callback_query"), cq.clone());
        let events = decode_update(&ctx, &Value::Dict(update));
        let [Inbound::Press(p)] = events.as_slice() else {
            t.failures
                .push(format!("[decode_press] {note}: no press from {}", show(cq)));
            continue;
        };
        t.run += 1;
        let data = match get(cq, "data") {
            Value::Str(s) => s.to_string_lossy().into_owned(),
            _ => String::new(),
        };
        t.check(&note, "choice", &p.choice.0, data);
        t.check(
            &note,
            "has a message",
            p.on.is_some(),
            truthy(get(cq, "message")),
        );
        t.check(
            &note,
            "edited",
            p.edited,
            truthy(get(get(cq, "message"), "edit_date")),
        );
        let private = matches!(get(get(get(cq, "message"), "chat"), "type"), Value::Str(s) if s.as_str() == Some("private"));
        t.check(
            &note,
            "kind",
            p.conv_kind,
            if private {
                ConvKind::Direct
            } else {
                ConvKind::Group
            },
        );
        // the id: Python answers only a press that has one
        t.check(
            &note,
            "id",
            p.id.native().is_empty(),
            !truthy(get(cq, "id")),
        );
    }
    t.done(20);
}

#[test]
fn decode_message_time_vectors() {
    let doc = load("decode_message_time");
    let mut t = Tally::new("decode_message_time");
    let ctx = DecodeCtx::default();
    for case in cases(&doc) {
        let input = get(case, "input");
        if has(case, "error") {
            t.skipped += 1;
            continue;
        }
        let mut msg = match get(input, "msg") {
            Value::Dict(d) => d.clone(),
            other => panic!("{other:?}"),
        };
        msg.insert(
            PyStr::from("chat"),
            pyjson::loads(r#"{"id":1,"type":"private"}"#).unwrap(),
        );
        let m = decode(&ctx, &Value::Dict(msg)).unwrap();
        t.run += 1;
        let want = !matches!(get(case, "output"), Value::Null);
        t.check(
            &show(get(input, "msg")),
            "sent_at is set",
            m.sent_at.is_some(),
            want,
        );
    }
    t.done(5);
}
