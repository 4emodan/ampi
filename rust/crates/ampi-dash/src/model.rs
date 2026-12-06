//! The daemon's replies as typed structs (P18), one per `hub.*` command. Every field has a default, so
//! a reply with fewer fields (a quiet install, an older daemon) still renders; a field of the wrong
//! type is an error ("unexpected reply"), never a silent substitute.

use std::collections::BTreeMap;
use std::fmt;

use serde::{Deserialize, Serialize};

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
    pub items: i64,
    pub label: String,
    pub args_summary: String,
    pub result: String,
    pub detail: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Home {
    pub pending: Vec<Pending>,
    pub stopped: bool,
    pub changes: String,
    pub watchers: Vec<HomeWatcher>,
    pub today: BTreeMap<String, i64>,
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
    pub risk: String,
    pub last: Option<f64>,
    pub deliver_waiting: Scalar,
    pub resume_waiting: bool,
    pub deliver: String,
    pub limits: Limits,
    pub description: String,
    pub actions_today: i64,
    pub triggers: Vec<String>,
    pub tools: Vec<String>,
    pub grants: Vec<Grant>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Watchers {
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
    pub off: Vec<String>,
    pub watchers: Vec<String>,
    pub private: bool,
    pub waiting: BTreeMap<String, String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Topics {
    pub topics: Vec<Topic>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct GivenRow {
    pub kind: String,
    pub key: Vec<Scalar>,
    pub what: String,
    pub until: Option<f64>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Given {
    pub given: Vec<GivenRow>,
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
    pub apps: Vec<PhoneApp>,
    pub waiting: BTreeMap<String, String>,
    pub confirm_on_phone: bool,
    pub guard: Vec<String>,
    pub known: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Section {
    pub title: String,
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
    pub sections: Vec<Section>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct AbilityOp {
    pub op: String,
    pub mode: String,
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
    pub modes: Vec<String>,
    pub ops: Vec<AbilityOp>,
    pub never: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct Abilities {
    pub scope: String,
    pub changes: String,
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
    pub actions: Vec<Action>,
    pub chat: Vec<Asked>,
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
