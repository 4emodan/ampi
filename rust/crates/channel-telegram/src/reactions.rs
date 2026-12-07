//! The reactions Telegram lets a bot set (`reactions.py:8-13`): `ALLOWED` and `ALIASES`, generated from Python 3.12.3
//! as escapes (several are sequences with a zero-width joiner or a variation selector, which no editor should touch).

use channel::ReactionSet;
/// `reactions.ALLOWED` (`reactions.py:8-10`), in code point order, as escapes.
const ALLOWED: &[&str] = &[
    "\u{2603}",
    "\u{26A1}",
    "\u{270D}",
    "\u{2764}",
    "\u{2764}\u{200D}\u{1F525}",
    "\u{1F192}",
    "\u{1F31A}",
    "\u{1F32D}",
    "\u{1F34C}",
    "\u{1F353}",
    "\u{1F37E}",
    "\u{1F383}",
    "\u{1F384}",
    "\u{1F385}",
    "\u{1F389}",
    "\u{1F3C6}",
    "\u{1F433}",
    "\u{1F440}",
    "\u{1F44C}",
    "\u{1F44D}",
    "\u{1F44E}",
    "\u{1F44F}",
    "\u{1F468}\u{200D}\u{1F4BB}",
    "\u{1F47B}",
    "\u{1F47E}",
    "\u{1F485}",
    "\u{1F48A}",
    "\u{1F48B}",
    "\u{1F494}",
    "\u{1F498}",
    "\u{1F4A9}",
    "\u{1F4AF}",
    "\u{1F525}",
    "\u{1F54A}",
    "\u{1F595}",
    "\u{1F5FF}",
    "\u{1F601}",
    "\u{1F607}",
    "\u{1F608}",
    "\u{1F60D}",
    "\u{1F60E}",
    "\u{1F610}",
    "\u{1F618}",
    "\u{1F621}",
    "\u{1F622}",
    "\u{1F628}",
    "\u{1F62D}",
    "\u{1F631}",
    "\u{1F634}",
    "\u{1F648}",
    "\u{1F649}",
    "\u{1F64A}",
    "\u{1F64F}",
    "\u{1F913}",
    "\u{1F914}",
    "\u{1F917}",
    "\u{1F91D}",
    "\u{1F921}",
    "\u{1F923}",
    "\u{1F928}",
    "\u{1F929}",
    "\u{1F92A}",
    "\u{1F92C}",
    "\u{1F92E}",
    "\u{1F92F}",
    "\u{1F937}",
    "\u{1F937}\u{200D}\u{2640}",
    "\u{1F937}\u{200D}\u{2642}",
    "\u{1F970}",
    "\u{1F971}",
    "\u{1F974}",
    "\u{1F984}",
    "\u{1FAE1}",
];
/// `reactions.ALIASES` (`reactions.py:11-12`).
const ALIASES: &[(&str, &str)] = &[
    ("\u{2705}", "\u{1F44C}"),
    ("\u{2611}", "\u{1F44C}"),
    ("\u{2714}", "\u{1F44C}"),
    ("\u{23F3}", "\u{1F440}"),
    ("\u{231B}", "\u{1F440}"),
    ("\u{1F504}", "\u{1F468}\u{200D}\u{1F4BB}"),
    ("\u{274C}", "\u{1F44E}"),
    ("\u{1F4DD}", "\u{270D}"),
    ("\u{2B50}", "\u{1F3C6}"),
    ("\u{2757}", "\u{26A1}"),
    ("\u{26A0}", "\u{1F928}"),
    ("\u{1F4A1}", "\u{1F913}"),
    ("\u{2753}", "\u{1F914}"),
    ("\u{1F680}", "\u{1F525}"),
];

/// The set `Channel::reaction_set` returns on Telegram.
#[must_use]
pub fn reaction_set() -> ReactionSet {
    ReactionSet::new(
        ALLOWED.iter().map(|s| (*s).to_owned()),
        ALIASES
            .iter()
            .map(|(k, v)| ((*k).to_owned(), (*v).to_owned())),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_sets_are_the_pythons() {
        let s = reaction_set();
        assert_eq!(s.allowed().len(), 73);
        assert_eq!(ALIASES.len(), 14);
        assert!(s.allows("\u{1F44D}") && s.allows("\u{1F44C}"));
        assert_eq!(s.alias("\u{2705}"), "\u{1F44C}");
        assert_eq!(s.alias("\u{1F44D}"), "\u{1F44D}");
        assert!(!s.allows("\u{2705}"));
        // `sorted(ALLOWED)` is code point order, which is UTF-8 byte order
        let v: Vec<&String> = s.allowed().iter().collect();
        assert!(v.windows(2).all(|w| w[0].chars().cmp(w[1].chars()).is_lt()));
    }
}
