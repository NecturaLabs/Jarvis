//! Match spans are UTF-8 byte ranges, shared by XML runs and Poppler words.
use regex::Regex;
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, ops::Range, sync::LazyLock};

#[derive(Clone, Copy, Deserialize, Serialize, Eq, PartialEq, Ord, PartialOrd, Debug)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Field {
    DateOfBirth,
    Email,
    Phone,
    RecordNumber,
}

pub(crate) type Counts = BTreeMap<Field, usize>;

// Put the trailing boundary inside the pattern. A longer international
// number can otherwise be mistaken for a rejected ten-digit prefix.
static PHONE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)((?:(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}|",
        r"\+\d(?:[ .()-]?\d){7,14})(?:\s*(?:ext\.?|x)\s*\d+)?)(?:\D|\z)"
    ))
    .unwrap()
});
static EMAIL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w.+%-]+@[\w.-]+\.\w+").unwrap());
static DATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)(?:\d{1,4}[-/. ](?:\d{1,2}|[a-z]{3,9})[-/. ]\d{2,4}|[a-z]{3,9} \d{1,2},? \d{4})\b",
    )
    .unwrap()
});
static RECORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w-]*\d[\w-]*").unwrap());
static AFTER_DOB: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(&format!(r"\A{}", DATE.as_str())).unwrap());
static AFTER_MRN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(&format!(r"\A{}", RECORD.as_str())).unwrap());
static DOB: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\b(?:date of birth|birth date|dob)\b[: #]*").unwrap());
static MRN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:(?:medical )?record (?:number|id)|mrn)\b[: #]*").unwrap()
});

impl Field {
    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::DateOfBirth => "date_of_birth",
            Self::RecordNumber => "record_number",
            Self::Email => "email",
            Self::Phone => "phone",
        }
    }

    fn label(self) -> Option<&'static Regex> {
        match self {
            Self::DateOfBirth => Some(&DOB),
            Self::RecordNumber => Some(&MRN),
            _ => None,
        }
    }

    pub(crate) fn find(self, text: &str, labeled: bool) -> Vec<Range<usize>> {
        if self == Self::Phone {
            let mut from = 0;
            let mut spans = vec![];
            while let Some(captures) = PHONE.captures_at(text, from) {
                let phone = captures.get(1).expect("number capture");
                if !text[..phone.start()]
                    .chars()
                    .next_back()
                    .is_some_and(char::is_numeric)
                {
                    spans.push(phone.range());
                }
                from = phone.end();
            }
            return spans;
        }
        let pattern = &**match self {
            Self::Email => &EMAIL,
            Self::Phone => &PHONE,
            Self::DateOfBirth => &DATE,
            Self::RecordNumber => &RECORD,
        };
        if !labeled && let Some(labels) = self.label() {
            return labels
                .find_iter(text)
                .filter_map(|label| {
                    let anchored = if self == Self::DateOfBirth {
                        &AFTER_DOB
                    } else {
                        &AFTER_MRN
                    };
                    let value = anchored.find(&text[label.end()..])?;
                    let start = if self == Self::RecordNumber && value.as_str().starts_with('-') {
                        label.start()
                    } else {
                        label.end()
                    };
                    Some(start..label.end() + value.end())
                })
                .collect();
        }
        pattern.find_iter(text).map(|m| m.range()).collect()
    }
}

pub(crate) fn label(text: &str) -> Option<Field> {
    let text = text.trim();
    [Field::DateOfBirth, Field::RecordNumber]
        .into_iter()
        .find(|f| {
            f.label()
                .and_then(|r| r.find(text))
                .is_some_and(|m| m.as_str() == text)
        })
}

pub(crate) fn spans(text: &str, counts: &mut Counts, header: Option<Field>) -> Vec<Range<usize>> {
    let mut spans = Vec::new();
    for (&field, count) in counts {
        let found = field.find(text, header == Some(field));
        *count += found.len();
        spans.extend(found);
    }
    spans.sort_unstable_by_key(|m| m.start);
    let mut merged: Vec<Range<usize>> = vec![];
    for range in spans {
        if let Some(prev) = merged.last_mut()
            && prev.end > range.start
        {
            prev.end = prev.end.max(range.end);
        } else {
            merged.push(range);
        }
    }
    merged
}
