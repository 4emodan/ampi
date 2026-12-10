//! The daemon's replies as typed structs (P18), one per `hub.*` command. Every field has a default, so
//! a reply with fewer fields (a quiet install, an older daemon) still renders; a field of the wrong
//! type is an error ("unexpected reply"), never a silent substitute.

use std::collections::BTreeMap;
use std::fmt;

use serde::{Deserialize, Serialize};

/// The most items a list in a reply may have. The log's page is 60 rows; a list of an ops adapter, a
/// topic list, a grant list are tens to a few hundred. Past it the reply is refused as unreadable, so a
/// reply of many tiny objects cannot become many large structs (P18, the README's memory numbers).
pub const MAX_LIST: usize = 1000;

fn list<'de, D, T>(d: D) -> Result<Vec<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    struct Capped<T>(std::marker::PhantomData<T>);
    impl<'de, T: Deserialize<'de>> serde::de::Visitor<'de> for Capped<T> {
        type Value = Vec<T>;

        fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            write!(f, "a list of at most {MAX_LIST} items")
        }

        fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<Vec<T>, A::Error> {
            let mut out = Vec::new();
            while let Some(item) = seq.next_element()? {
                if out.len() == MAX_LIST {
                    return Err(serde::de::Error::custom("a list is too long"));
                }
                out.push(item);
            }
            Ok(out)
        }
    }
    d.deserialize_seq(Capped(std::marker::PhantomData))
}
/// A field the daemon sends as `null` when its database column is empty (`audit.items`, `watchers.risk`,
/// `watchers.description`): null reads as the default. Any other wrong type is still an error.
fn nullable<'de, D, T>(d: D) -> Result<T, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de> + Default,
{
    Ok(Option::<T>::deserialize(d)?.unwrap_or_default())
}

/// A JSON scalar (a route value, a limit, a revoke key part).
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum Scalar {
    #[default]
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
}

impl fmt::Display for Scalar {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Scalar::Null => Ok(()),
            Scalar::Bool(b) => write!(f, "{b}"),
            Scalar::Int(i) => write!(f, "{i}"),
            Scalar::Float(x) => write!(f, "{x}"),
            Scalar::Str(s) => f.write_str(s),
        }
    }
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Pending {
    pub id: i64,
    pub at: Option<f64>,
    pub expires: Option<f64>,
    pub kind: String,
    pub summary: String,
}

/// One of a request's buttons. `confirm`: high risk, so the page asks twice.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Button {
    pub key: String,
    pub label: String,
    pub confirm: bool,
}

/// `hub.request`: one request in full. No buttons once it is answered.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct AskedFor {
    pub id: i64,
    pub at: Option<f64>,
    pub expires: Option<f64>,
    pub status: String,
    pub summary: String,
    pub reason: String,
    pub result: String,
    #[serde(deserialize_with = "list")]
    pub buttons: Vec<Button>,
}

/// `hub.decide`: what became of the request.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Decided {
    pub status: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct HomeWatcher {
    pub scope: String,
    pub name: String,
    pub status: String,
    pub actions_today: i64,
    pub last: Option<f64>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Action {
    pub id: i64,
    pub name: String,
    pub op: String,
    pub status: String,
    pub at: Option<f64>,
    #[serde(deserialize_with = "nullable")]
    pub items: i64,
    pub label: String,
    pub args_summary: String,
    pub result: String,
    #[serde(deserialize_with = "list")]
    pub detail: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Home {
    #[serde(deserialize_with = "list")]
    pub pending: Vec<Pending>,
    pub stopped: bool,
    pub changes: String,
    #[serde(deserialize_with = "list")]
    pub watchers: Vec<HomeWatcher>,
    pub today: BTreeMap<String, i64>,
    #[serde(deserialize_with = "list")]
    pub recent: Vec<Action>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Limits {
    pub runs_per_day: Scalar,
    pub llm_calls_per_day: Scalar,
    pub actions_per_day: Scalar,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Grant {
    pub op: String,
    pub route: BTreeMap<String, Scalar>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Watcher {
    pub scope: String,
    pub name: String,
    pub status: String,
    #[serde(deserialize_with = "nullable")]
    pub risk: String,
    pub last: Option<f64>,
    pub deliver_waiting: Scalar,
    pub resume_waiting: bool,
    pub deliver: String,
    pub limits: Limits,
    #[serde(deserialize_with = "nullable")]
    pub description: String,
    pub actions_today: i64,
    #[serde(deserialize_with = "list")]
    pub triggers: Vec<String>,
    #[serde(deserialize_with = "list")]
    pub tools: Vec<String>,
    #[serde(deserialize_with = "list")]
    pub grants: Vec<Grant>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Watchers {
    #[serde(deserialize_with = "list")]
    pub watchers: Vec<Watcher>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Topic {
    pub scope: String,
    pub title: String,
    #[serde(rename = "where")]
    pub place: String,
    pub role: String,
    pub seen: Option<f64>,
    pub set: i64,
    pub changes: String,
    #[serde(deserialize_with = "list")]
    pub off: Vec<String>,
    #[serde(deserialize_with = "list")]
    pub watchers: Vec<String>,
    pub private: bool,
    pub waiting: BTreeMap<String, String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Topics {
    #[serde(deserialize_with = "list")]
    pub topics: Vec<Topic>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct GivenRow {
    pub kind: String,
    #[serde(deserialize_with = "list")]
    pub key: Vec<Scalar>,
    pub what: String,
    pub until: Option<f64>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Given {
    #[serde(deserialize_with = "list")]
    pub given: Vec<GivenRow>,
}

/// One entry of the owner's personal info. `fields` are the form's; a card's number is masked, its CVC absent.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct InfoEntry {
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub rev: String,
    pub default: bool,
    pub search: bool,
    pub revealable: bool,
    pub fields: BTreeMap<String, String>,
}

/// `hub.info`.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Info {
    #[serde(deserialize_with = "list")]
    pub entries: Vec<InfoEntry>,
}

/// `hub.infosave`. `lost`: Google Maps did not find the new address.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct InfoSaved {
    pub changed: i64,
    pub entry: String,
    pub lost: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct PhoneApp {
    pub app: String,
    pub label: String,
    pub system: bool,
    pub mode: String,
    pub explicit: bool,
    pub from: String,
    pub never: bool,
    pub note: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Phone {
    pub configured: bool,
    pub default: String,
    #[serde(deserialize_with = "list")]
    pub apps: Vec<PhoneApp>,
    pub waiting: BTreeMap<String, String>,
    pub confirm_on_phone: bool,
    #[serde(deserialize_with = "list")]
    pub guard: Vec<String>,
    pub known: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Section {
    pub title: String,
    #[serde(deserialize_with = "list")]
    pub rows: Vec<OverviewRow>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct OverviewRow {
    pub what: String,
    pub now: String,
    #[serde(rename = "where")]
    pub place: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Overview {
    #[serde(deserialize_with = "list")]
    pub sections: Vec<Section>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct AbilityOp {
    pub op: String,
    pub mode: String,
    #[serde(deserialize_with = "list")]
    pub modes: Vec<String>,
    pub write: bool,
    pub now: Option<String>,
    pub label: String,
    pub rule: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Adapter {
    pub adapter: String,
    pub name: String,
    pub mode: String,
    #[serde(deserialize_with = "list")]
    pub modes: Vec<String>,
    #[serde(deserialize_with = "list")]
    pub ops: Vec<AbilityOp>,
    #[serde(deserialize_with = "list")]
    pub never: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Abilities {
    pub scope: String,
    pub changes: String,
    #[serde(deserialize_with = "list")]
    pub adapters: Vec<Adapter>,
    pub waiting: BTreeMap<String, String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Asked {
    pub id: i64,
    pub at: Option<f64>,
    pub status: String,
    pub summary: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Change {
    pub at: Option<f64>,
    pub scope: String,
    pub op: String,
    pub old: String,
    pub new: String,
    pub how: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Activity {
    #[serde(rename = "watchers")]
    #[serde(deserialize_with = "list")]
    pub actions: Vec<Action>,
    #[serde(deserialize_with = "list")]
    pub chat: Vec<Asked>,
    #[serde(deserialize_with = "list")]
    pub changes: Vec<Change>,
}

/// What a write answers: only the approval id is used (the rest is for Telegram's notice).
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Done {
    pub approval: Option<i64>,
    pub changed: Scalar,
}

impl Done {
    pub fn changed(&self) -> i64 {
        match &self.changed {
            Scalar::Int(i) => *i,
            _ => 0,
        }
    }
}

/// `{"ok": true, "session": "..."}`
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Login {
    pub session: String,
}

/// What the dashboard's own pages need of the "nothing" replies (logout, deliver to main chat).
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Empty {}

pub const MODES: [&str; 4] = ["off", "ask", "default", "report"];
pub const PHONE_MODES: [&str; 4] = ["off", "read", "ask", "full"];

pub fn mode_word(m: &str) -> &str {
    match m {
        "off" => "Off",
        "ask" => "Ask",
        "default" => "Usual",
        "report" => "Report",
        "read" => "Read",
        "full" => "Full",
        other => other,
    }
}
