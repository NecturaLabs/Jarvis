//! Countries and their clocks from this PC's time zone database, and regions answered at their main
//! city. Nothing is sent anywhere.

use std::{
    collections::{BTreeMap, HashMap, HashSet},
    fs,
    path::Path,
    sync::LazyLock,
};

use jiff::{Timestamp, tz::TimeZone};
use unicode_normalization::{UnicodeNormalization as _, char::is_combining_mark};

use crate::facts::{FACTS, Region};

/// The folders the time zone database may be in, as Python looks for it.
const FOLDERS: [&str; 4] = [
    "/usr/share/zoneinfo",
    "/usr/lib/zoneinfo",
    "/usr/share/lib/zoneinfo",
    "/etc/zoneinfo",
];

/// A name in lower-case words without marks: "The United States!" is "united states".
pub fn bare(text: &str) -> String {
    let mut plain = String::new();
    for c in text.nfkd().filter(|c| !is_combining_mark(*c)) {
        match c {
            '.' => {}
            'ß' | 'ẞ' => plain.push_str("ss"),
            c => {
                let c = c.to_ascii_lowercase();
                let kept = c.is_ascii_lowercase() || c.is_ascii_digit();
                plain.push(if kept { c } else { ' ' });
            }
        }
    }
    let words: Vec<&str> = plain.split_ascii_whitespace().collect();
    let words = words.join(" ");
    words.strip_prefix("the ").unwrap_or(&words).to_owned()
}

/// One of a country's zones, and its row in the database's table.
#[derive(Clone, Debug)]
pub struct Zone {
    pub name: String,
    comment: String,
    row: usize,
}

impl Zone {
    /// "America/Los_Angeles" is "Los Angeles".
    pub fn city(&self) -> String {
        let city = self.name.rsplit('/').next().unwrap_or_default();
        city.replace('_', " ")
    }
}

#[derive(Debug)]
pub struct Country {
    pub code: String,
    pub zones: Vec<Zone>,
}

struct Countries {
    all: Vec<Country>,
    named: HashMap<String, usize>,
    leading: HashSet<String>,
}

static COUNTRIES: LazyLock<Countries> = LazyLock::new(Countries::read);

fn rows(name: &str) -> Vec<Vec<String>> {
    let file = FOLDERS.iter().map(|folder| Path::new(folder).join(name));
    let text = file
        .filter(|path| path.is_file())
        .find_map(|path| fs::read_to_string(path).ok());
    let text = text.unwrap_or_default();
    text.lines()
        .filter(|line| !line.trim().is_empty() && !line.starts_with('#'))
        .map(|line| line.split('\t').map(str::to_owned).collect())
        .collect()
}

impl Countries {
    fn read() -> Self {
        let mut zones: HashMap<String, Vec<Zone>> = HashMap::new();
        for (row, columns) in rows("zone.tab").into_iter().enumerate() {
            let mut columns = columns.into_iter();
            let code = columns.next().unwrap_or_default();
            if let Some(name) = columns.nth(1) {
                let comment = columns.next().unwrap_or_default();
                zones
                    .entry(code)
                    .or_default()
                    .push(Zone { name, comment, row });
            }
        }
        let mut all: Vec<Country> = Vec::new();
        let mut official: Vec<String> = Vec::new();
        for columns in rows("iso3166.tab") {
            if let [code, name] = &columns[..]
                && let Some(zones) = zones.remove(code)
            {
                let code = code.clone();
                all.push(Country { code, zones });
                official.push(name.clone());
            }
        }
        let mut named: HashMap<String, usize> = HashMap::new();
        for (said, code) in &FACTS.countries.also {
            if let Some(at) = all.iter().position(|country| country.code == *code) {
                named.insert(said.clone(), at);
            }
        }
        let mut bases: BTreeMap<String, Vec<usize>> = BTreeMap::new();
        for (at, name) in official.iter().enumerate() {
            let (said, base) = names(name);
            for name in said {
                named.entry(name).or_insert(at);
            }
            bases.entry(base).or_default().push(at);
        }
        for (base, sharing) in bases {
            if let [only] = sharing[..] {
                named.entry(base).or_insert(only);
            }
        }
        let leading = rows("zonenow.tab");
        let leading = leading
            .into_iter()
            .filter_map(|columns| columns.into_iter().nth(2));
        Self {
            all,
            named,
            leading: leading.collect(),
        }
    }
}

/// How a name in the database is said, and what it is without its note: "Korea (South)" is "korea
/// south" and "south korea", and "korea" only when no other country is called so.
fn names(official: &str) -> (Vec<String>, String) {
    let noted = official
        .strip_suffix(')')
        .and_then(|name| name.split_once('('))
        .filter(|(base, note)| !base.is_empty() && !note.is_empty() && !note.contains(')'));
    let Some((base, note)) = noted else {
        return (vec![bare(official)], bare(official));
    };
    let (base, note) = (bare(base), bare(note));
    (vec![bare(official), format!("{note} {base}")], base)
}

/// Whether the database's tables are on this PC. Without them no country is known.
pub fn known() -> bool {
    !COUNTRIES.all.is_empty()
}

/// The country a place names, or `None` for a city or anything else. It may say what it is: "Georgia
/// (country)", "the country of Georgia".
pub fn country(place: &str) -> Option<&'static Country> {
    let said = bare(place);
    let name = said.strip_prefix("country of ").unwrap_or(&said);
    let name = name.strip_suffix(" country").unwrap_or(name);
    let name = name.strip_suffix(" the").unwrap_or(name);
    let named = &COUNTRIES.named;
    let at = named.get(&said).or_else(|| named.get(name))?;
    COUNTRIES.all.get(*at)
}

/// The seconds a zone's clock is ahead of UTC, or `None` for a zone the database lacks.
pub fn offset(zone: &str, now: Timestamp) -> Option<i32> {
    Some(TimeZone::get(zone).ok()?.to_offset(now).seconds())
}

/// One zone for each time the country's clocks show, from east to west. Of the zones with one time,
/// the one said covers its largest city or its main area.
pub fn clocks(country: &Country, now: Timestamp) -> Option<Vec<&Zone>> {
    let mut groups: BTreeMap<i32, Vec<&Zone>> = BTreeMap::new();
    for zone in &country.zones {
        groups
            .entry(offset(&zone.name, now)?)
            .or_default()
            .push(zone);
    }
    let rank = |zone: &&Zone| {
        let main = main_area(&zone.comment);
        let size = if main {
            zone.row
        } else {
            zone.comment.chars().count()
        };
        (
            !FACTS.countries.principal.contains(&zone.name),
            !COUNTRIES.leading.contains(&zone.name),
            !main,
            size,
            zone.row,
        )
    };
    let groups = groups.into_values().rev();
    groups
        .map(|zones| zones.into_iter().min_by_key(rank))
        .collect()
}

/// Whether a table's comment marks the zone of most of a country.
fn main_area(comment: &str) -> bool {
    comment
        .split(|c: char| !(c.is_alphanumeric() || c == '_'))
        .any(|word| matches!(word.to_lowercase().as_str(), "most" | "mainland"))
}

static REGIONS: LazyLock<HashMap<String, &'static Region>> = LazyLock::new(|| {
    let rows = FACTS.regions.rows.iter();
    rows.map(|region| (bare(&region.name), region)).collect()
});

fn needs_a_word(name: &str) -> bool {
    FACTS.regions.need_a_word.iter().any(|known| known == name)
}

/// The region that a name said alone may also mean: "Georgia" is the country first.
pub fn also_meant(place: &str) -> Option<&'static Region> {
    let name = bare(place);
    needs_a_word(&name)
        .then(|| REGIONS.get(&name).copied())
        .flatten()
}

const KINDS: [&str; 3] = ["state", "province", "territory"];

/// The state, province or territory a place names. It may say what it is ("the state of Texas") or
/// its country ("Florida, US").
pub fn region(place: &str) -> Option<&'static Region> {
    let said = bare(place);
    let of = KINDS
        .iter()
        .find_map(|kind| said.strip_prefix(&format!("{kind} of ")[..]));
    let of = of.filter(|name| !name.is_empty()).unwrap_or(&said);
    let stripped = KINDS
        .iter()
        .find_map(|kind| of.strip_suffix(&format!(" {kind}")[..]));
    let stripped = stripped.filter(|name| !name.is_empty()).unwrap_or(of);
    // As it was said first: "territory" in "Northern Territory" is part of the name.
    for name in [&said[..], of, stripped] {
        if let Some(region) = REGIONS.get(name) {
            return (name != said || !needs_a_word(name)).then_some(*region);
        }
    }
    let countries = &FACTS.regions.countries;
    countries.iter().find_map(|(code, words)| {
        words.iter().find_map(|word| {
            let name = stripped.strip_suffix(&format!(" {word}")[..])?;
            let region = REGIONS.get(name)?;
            (region.country == *code).then_some(*region)
        })
    })
}
