//! Every entry of `tests/vectors/py_unicode_tables.json` against the compiled-in tables and the predicates built on
//! them. The file is read again here with `pyjson` (the build script used `serde_json`), so a mistake in the code
//! generation shows up as a difference.

// The helpers are not `#[test]` functions, which is all `clippy.toml` exempts from the unwrap/expect lints.
#![allow(clippy::unwrap_used, clippy::expect_used)]

mod common;

/// The ranges of one table.
type Ranges = Vec<(u32, u32)>;
/// A per-code-point predicate of `pytext::chars`.
type Pred = fn(u32) -> bool;

use common::{get, int, list, text, vector};
use pytext::chars::{self, Category};
use pytext::{PyRegex, tables};

/// The ranges of one table of the JSON file.
fn ranges(doc: &pyjson::Value, name: &str) -> Vec<(u32, u32)> {
    list(get(get(doc, "tables"), name))
        .iter()
        .map(|pair| {
            let p = list(pair);
            assert_eq!(p.len(), 2, "{name}");
            (
                u32::try_from(int(&p[0])).unwrap(),
                u32::try_from(int(&p[1])).unwrap(),
            )
        })
        .collect()
}

fn in_ranges(r: &[(u32, u32)], cp: u32) -> bool {
    r.iter().any(|&(a, b)| a <= cp && cp <= b)
}

#[test]
fn sigma_tables_are_those_of_the_file() {
    let doc = vector("py_unicode_tables.json");
    assert_eq!(
        tables::SIGMA_CASE_IGNORABLE,
        ranges(&doc, "sigma_case_ignorable")
    );
    assert_eq!(tables::SIGMA_CASED, ranges(&doc, "sigma_cased"));
    // U+1171E (Ahom consonant sign medial ra) is case-ignorable in Unicode 15, as a nonspacing mark
    assert!(pytext::tables::contains(
        tables::SIGMA_CASE_IGNORABLE,
        0x1171E
    ));
    // the two sets are disjoint by construction
    for &(a, b) in tables::SIGMA_CASED {
        assert!(
            !in_ranges(tables::SIGMA_CASE_IGNORABLE, a)
                && !in_ranges(tables::SIGMA_CASE_IGNORABLE, b)
        );
    }
}

#[test]
fn versions_are_those_of_the_reference_python() {
    let doc = vector("py_unicode_tables.json");
    assert_eq!(text(get(&doc, "python")), tables::PYTHON_VERSION);
    assert_eq!(text(get(&doc, "unidata_version")), tables::UNIDATA_VERSION);
    assert_eq!(tables::PYTHON_VERSION, "3.12.3");
    assert_eq!(tables::UNIDATA_VERSION, "15.0.0");
}

#[test]
fn every_predicate_agrees_with_its_table_for_every_code_point() {
    let doc = vector("py_unicode_tables.json");
    let preds: [(&str, Pred); 12] = [
        ("re_w", chars::re_word),
        ("re_s", chars::re_space),
        ("re_d", chars::re_digit),
        ("str_isspace", chars::isspace),
        ("str_strip_default", chars::is_strip_space),
        ("str_splitlines_break", chars::is_line_break),
        ("str_isalpha", chars::isalpha),
        ("str_isdecimal", chars::isdecimal),
        ("str_isdigit", chars::isdigit),
        ("str_isnumeric", chars::isnumeric),
        ("str_isalnum", chars::isalnum),
        ("str_isprintable", chars::isprintable),
    ];
    let mut entries = 0;
    for (name, pred) in preds {
        let r = ranges(&doc, name);
        entries += r.len();
        // sorted walk instead of a scan per code point
        let mut members = vec![false; 0x11_0000];
        for &(a, b) in &r {
            for cp in a..=b {
                members[cp as usize] = true;
            }
        }
        for cp in 0..=0x10FFFF_u32 {
            assert_eq!(pred(cp), members[cp as usize], "{name}: U+{cp:04X}");
        }
        // and just past the end: not a code point, never a member
        assert!(!pred(0x11_0000), "{name}");
    }
    assert!(entries > 3000, "{entries} table entries checked");
}

#[test]
fn categories_agree_with_their_tables_for_every_code_point() {
    let doc = vector("py_unicode_tables.json");
    let cats = [
        ("category_Cc", Category::Cc),
        ("category_Cf", Category::Cf),
        ("category_Cs", Category::Cs),
        ("category_Co", Category::Co),
        ("category_Cn", Category::Cn),
        ("category_Mn", Category::Mn),
        ("category_Mc", Category::Mc),
        ("category_Me", Category::Me),
        ("category_Zs", Category::Zs),
        ("category_Zl", Category::Zl),
        ("category_Zp", Category::Zp),
    ];
    let tables: Vec<(Ranges, Category)> = cats.iter().map(|&(n, c)| (ranges(&doc, n), c)).collect();
    for cp in 0..=0x10FFFF_u32 {
        let owners: Vec<Category> = tables
            .iter()
            .filter(|(r, _)| in_ranges(r, cp))
            .map(|&(_, c)| c)
            .collect();
        assert!(
            owners.len() <= 1,
            "U+{cp:04X} is in several category tables: {owners:?}"
        );
        let want = owners.first().copied().unwrap_or(Category::Other);
        assert_eq!(chars::category(cp), want, "U+{cp:04X}");
    }
    assert_eq!(chars::category(0x11_0000), Category::Other);
    // the surrogates are Cs and answered although a Rust char cannot hold them
    assert_eq!(chars::category(0xD800), Category::Cs);
    assert!(chars::is_unassigned(0x0378));
    assert!(!chars::is_unassigned(0x0041));
}

#[test]
fn char_forms_equal_the_u32_forms() {
    for c in [
        'a',
        '_',
        ' ',
        '\u{85}',
        '\u{a0}',
        '\u{2003}',
        '\u{200b}',
        '\u{1d7ce}',
        '\u{ff11}',
        '\u{b2}',
        '\u{bd}',
    ] {
        let cp = u32::from(c);
        assert_eq!(chars::re_word_char(c), chars::re_word(cp));
        assert_eq!(chars::re_space_char(c), chars::re_space(cp));
        assert_eq!(chars::re_digit_char(c), chars::re_digit(cp));
        assert_eq!(chars::isspace_char(c), chars::isspace(cp));
        assert_eq!(chars::isalnum_char(c), chars::isalnum(cp));
        assert_eq!(chars::isprintable_char(c), chars::isprintable(cp));
    }
}

#[test]
fn the_tables_say_what_python_says_about_the_classic_traps() {
    // facts printed by Python 3.12.3
    assert!(
        chars::re_space(0x1c) && chars::re_space(0x1f),
        r"\s includes the information separators"
    );
    assert!(chars::re_space(0x85) && chars::re_space(0xa0));
    assert!(
        !chars::re_space(0x200b),
        "zero width space is not whitespace"
    );
    assert!(chars::re_word(0xb2), r"\w holds superscript two (isalnum)");
    assert!(chars::re_word(u32::from('_')));
    assert!(
        !chars::re_digit(0xb2) && chars::re_digit(0x0663),
        r"\d is Nd only"
    );
    assert!(chars::isdigit(0xb2) && !chars::isdecimal(0xb2));
    assert!(chars::isnumeric(0xbd) && !chars::isdigit(0xbd));
    assert!(
        !chars::re_word(0x0301),
        "a combining acute accent is not a word character"
    );
    assert!(chars::isspace(0x1c) && !chars::isspace(0x200b));
}

#[test]
fn lower_special_and_lower_to_ascii_entries() {
    let doc = vector("py_unicode_tables.json");
    let mut seen = 0;
    for key in ["lower_special", "lower_to_ascii"] {
        for item in list(get(&doc, key)) {
            let pair = list(item);
            let cp = u32::try_from(int(&pair[0])).unwrap();
            let want = text(&pair[1]);
            let c = char::from_u32(cp).unwrap();
            assert_eq!(
                pytext::strs::lower(&c.to_string()),
                want,
                "{key}: U+{cp:04X}"
            );
            seen += 1;
        }
    }
    assert!(seen >= 2);
    // the compiled-in copies equal the file
    assert_eq!(tables::LOWER_SPECIAL, [(304, "i\u{307}")]);
    assert_eq!(tables::LOWER_TO_ASCII, [(8490, "k")]);
    // and every other character lower-cases to exactly one character (no other multi-character mapping in 15.0)
    for cp in (0..=0x10FFFF_u32).filter_map(char::from_u32) {
        if tables::LOWER_SPECIAL
            .iter()
            .any(|&(s, _)| s == u32::from(cp))
        {
            continue;
        }
        let low = pytext::strs::lower(&cp.to_string());
        assert_eq!(
            low.chars().count(),
            1,
            "U+{:04X} lower-cases to {low:?}",
            u32::from(cp)
        );
        if chars::is_unassigned(u32::from(cp)) {
            assert_eq!(
                low,
                cp.to_string(),
                "U+{:04X} is unassigned in Unicode 15.0 and stays as it is",
                u32::from(cp)
            );
        }
    }
}

#[test]
fn ignorecase_ascii_entries_are_what_a_case_insensitive_letter_matches() {
    let doc = vector("py_unicode_tables.json");
    let ic = get(&doc, "ignorecase_ascii");
    let pyjson::Value::Dict(map) = ic else {
        panic!("not a dict")
    };
    assert_eq!(map.len(), tables::IGNORECASE_ASCII.len());
    for (letter, cps) in map {
        let letter = letter.to_string_lossy().into_owned();
        let want: Vec<u32> = list(cps)
            .iter()
            .map(|v| u32::try_from(int(v)).unwrap())
            .collect();
        let compiled = tables::IGNORECASE_ASCII
            .iter()
            .find(|(l, _)| *l == letter)
            .expect("letter in the compiled table");
        assert_eq!(compiled.1, want.as_slice(), "{letter}");
        let re = PyRegex::from_flag_bits(&letter, 2).unwrap();
        // every non-ASCII code point: matches exactly when listed
        for cp in (0x80..=0x10FFFF_u32).filter_map(char::from_u32) {
            let got = re.fullmatch(&cp.to_string()).unwrap().is_some();
            assert_eq!(
                got,
                want.contains(&u32::from(cp)),
                "re.I {letter:?} against U+{:04X}",
                u32::from(cp)
            );
        }
        // the ASCII letter matches both cases
        assert!(re.fullmatch(&letter.to_uppercase()).unwrap().is_some());
        assert!(re.fullmatch(&letter).unwrap().is_some());
    }
}
