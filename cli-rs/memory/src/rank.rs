//! Finding memories by the words they share, as `jarvis/longterm/store.py` does.
//!
//! A word that few memories hold counts for more than one that most hold. The index adds the weights
//! up, and a lookup reads a bounded part of it, so it costs about the same however many are kept.
use crate::{Error, file, rules};
use jarvis_contracts::{Json, MEMORY};
use rusqlite::{Connection, ToSql, params, params_from_iter};
use std::collections::{HashMap, HashSet};

pub const RANKING: Json = MEMORY.at("ranking");
pub const SCAN_ROWS: i64 = RANKING.at("scan_rows").whole() as i64;
const COUNT_ROWS: i64 = RANKING.at("count_rows").whole() as i64;
/// Counts from a store smaller than this say little, so weights are worked out as if it held as many.
const SMALL: i64 = RANKING.at("small").whole() as i64;
/// What a word counts, of the words shared, that a memory holds only in another form.
const NEAR_MATCH: f64 = RANKING.at("near_match").number();
/// The shortest word that is looked for with an ending, and the most letters one may have.
const STEM: usize = 4;
const ENDING: usize = 2;

/// A word asked for, the words of the index that are it or a form of it, and how many hold one.
pub struct Word {
    pub word: String,
    forms: Vec<String>,
    pub holders: i64,
}

/// What a lookup asks of the index: words, what sharing each is worth, and how many to give.
pub struct Ask<'a> {
    pub words: &'a [Word],
    pub weights: &'a [f64],
    pub depth: usize,
    /// Only the texts of the memories count, not their topics.
    pub text_only: bool,
    /// Whether a memory that shares that much, or could with the words not read yet, is still wanted.
    pub viable: &'a dyn Fn(f64, f64) -> bool,
}

/// What a memory shares with a lookup: the weight of the words, and how many they are.
pub type Shared = (f64, f64);

/// What sharing a word is worth when `holders` of `count` memories hold it.
pub fn weight(count: i64, holders: i64) -> f64 {
    let count = count.max(SMALL).max(holders) as f64;
    let holders = holders as f64;
    (1.0 + (count - holders + 0.5) / (holders + 0.5)).ln()
}

/// Whether two words of the index are one word in two forms: one is the other plus an ending.
///
/// An ending of one letter on a word of four, of up to two on a longer one. Crude, and the same in
/// every language.
pub fn near(one: &str, other: &str) -> bool {
    let (one_length, other_length) = (one.chars().count(), other.chars().count());
    let (short, long) = if one_length <= other_length {
        (one, other)
    } else {
        (other, one)
    };
    let ending = match one_length.min(other_length) {
        STEM => 1,
        length if length > STEM => ENDING,
        _ => 0,
    };
    long.starts_with(short) && one_length.abs_diff(other_length) <= ending
}

/// An index query for any of `terms`, each a quoted string and never syntax.
fn quoted<'a>(terms: impl Iterator<Item = &'a String>) -> String {
    let terms: Vec<_> = terms
        .map(|term| format!("\"{}\"", term.replace('"', "\"\"")))
        .collect();
    terms.join(" OR ")
}

fn column(query: &str, text_only: bool) -> String {
    if text_only {
        format!("{{text}} : ({query})")
    } else {
        query.to_owned()
    }
}

/// The words of `text` that say what it is about: no grammar word and no lone letter.
pub fn content_words(db: &Connection, text: &str, language: &str) -> Result<Vec<String>, Error> {
    file::scratch(db)?;
    db.execute(
        "INSERT INTO temp.asked(rowid, words) VALUES (1, ?1)",
        [text],
    )?;
    let mut found = db.prepare_cached("SELECT term FROM temp.asked_vocab")?;
    let found: Vec<String> = found
        .query_map([], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    db.execute("DELETE FROM temp.asked", [])?;
    let says = |word: &String| word.chars().nth(1).is_some() && !rules::is_grammar(word, language);
    Ok(found.into_iter().filter(says).collect())
}

/// The words of the index that are `word` or a form of it, with how many memories hold each.
fn forms(db: &Connection, word: &str, text_only: bool) -> Result<Vec<(String, i64)>, Error> {
    let length = word.chars().count();
    let stem: String = if length >= STEM {
        word.chars().take(STEM.max(length - ENDING)).collect()
    } else {
        word.to_owned()
    };
    let (terms, only) = if text_only {
        file::scratch(db)?;
        ("temp.memory_column", " AND col = 'text'")
    } else {
        ("memory_vocab", "")
    };
    // One read of the vocabulary for each word, and no more rows than a form can have.
    let mut rows = db.prepare_cached(&format!(
        "SELECT term, doc FROM {terms} WHERE term >= ?1 AND term < ?2
         AND length(term) BETWEEN ?3 AND ?4{only}"
    ))?;
    let (least, most) = (length as i64 - ENDING as i64, (length + ENDING) as i64);
    let rows = rows.query_map(
        params![stem, format!("{stem}\u{10ffff}"), least, most],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let mut found: Vec<(String, i64)> = rows.collect::<Result<_, _>>()?;
    found.retain(|(term, _)| term == word || near(word, term));
    Ok(found)
}

/// Each of `words` that some memory holds, in some form, with how many do.
///
/// The holders are read off the index's own counts. A memory that holds two forms counts once, for as
/// many words as `COUNT_ROWS` holders allow in all; past that the counts of the forms are added.
pub fn words(db: &Connection, words: &[String], text_only: bool) -> Result<Vec<Word>, Error> {
    let mut found = Vec::new();
    let mut room = COUNT_ROWS;
    for word in words {
        let forms = forms(db, word, text_only)?;
        if forms.is_empty() {
            continue;
        }
        let mut holders = forms.iter().map(|(_, held)| held).sum();
        let forms: Vec<_> = forms.into_iter().map(|(form, _)| form).collect();
        if forms.len() > 1 && holders <= room {
            room -= holders;
            holders = db
                .prepare_cached("SELECT count(*) FROM memory_words WHERE memory_words MATCH ?1")?
                .query_row([column(&quoted(forms.iter()), text_only)], |row| row.get(0))?;
        }
        found.push(Word {
            word: word.clone(),
            forms,
            holders,
        });
    }
    Ok(found)
}

/// What up to `ask.depth` memories share of `ask.words`.
///
/// Words are taken rarest first until their holders add up to `SCAN_ROWS`. The rest are weighed for
/// the candidates afterwards, from the text of each, and only for those that could still be wanted.
/// When even the rarest word has more holders, the newest of its holders are the candidates; and where
/// the words read give fewer memories than asked for, the newest holders of the others fill the rest.
pub fn rank(db: &Connection, ask: &Ask<'_>) -> Result<HashMap<i64, Shared>, Error> {
    let mut order: Vec<usize> = (0..ask.words.len()).collect();
    order.sort_by_key(|&at| ask.words[at].holders);
    let mut rows = 0;
    let mut chosen = 0;
    for &at in &order {
        if chosen > 0 && rows + ask.words[at].holders > SCAN_ROWS {
            break;
        }
        chosen += 1;
        rows += ask.words[at].holders;
    }
    let (chosen, rest) = order.split_at(chosen);
    if chosen.is_empty() {
        return Ok(HashMap::new());
    }
    let scanned = rows <= SCAN_ROWS;
    let left = if scanned { rest } else { &order[..] };
    let mut found = if scanned {
        scan(db, ask, chosen)?
    } else {
        HashMap::new()
    };
    if !left.is_empty() && found.len() < ask.depth {
        for id in newest(db, ask, if scanned { left } else { chosen })? {
            if found.len() < ask.depth {
                found.entry(id).or_insert((0.0, 0.0));
            }
        }
    }
    if left.is_empty() {
        Ok(found)
    } else {
        completed(db, ask, found, left)
    }
}

/// The weight and the words that `ask.depth` memories share of the words `chosen`, best first.
fn scan(db: &Connection, ask: &Ask<'_>, chosen: &[usize]) -> Result<HashMap<i64, Shared>, Error> {
    let mut args: Vec<Box<dyn ToSql>> = Vec::new();
    let mut parts = Vec::new();
    for &at in chosen {
        let word = &ask.words[at];
        // The memories that hold the word itself, and those that hold it only in another form.
        let exact = quoted(word.forms.iter().filter(|form| **form == word.word));
        let near = quoted(word.forms.iter().filter(|form| **form != word.word));
        let near = match (near.is_empty(), exact.is_empty()) {
            (true, _) => String::new(),
            (false, true) => near,
            (false, false) => format!("({near}) NOT {exact}"),
        };
        for (share, query) in [(1.0, exact), (NEAR_MATCH, near)] {
            if !query.is_empty() {
                parts.push(
                    "SELECT rowid AS id, ? AS worth, ? AS sure FROM memory_words WHERE memory_words MATCH ?",
                );
                args.push(Box::new(ask.weights[at]));
                args.push(Box::new(share));
                args.push(Box::new(column(&query, ask.text_only)));
            }
        }
    }
    args.push(Box::new(ask.depth as i64));
    let mut rows = db.prepare(&format!(
        "SELECT id, sum(worth), sum(sure) FROM ({}) GROUP BY id ORDER BY sum(worth) DESC, id DESC
         LIMIT ?",
        parts.join(" UNION ALL ")
    ))?;
    let rows = rows.query_map(params_from_iter(args), |row| {
        Ok((row.get(0)?, (row.get(1)?, row.get(2)?)))
    })?;
    Ok(rows.collect::<Result<_, _>>()?)
}

/// The newest `ask.depth` memories that hold any of the words `among`.
fn newest(db: &Connection, ask: &Ask<'_>, among: &[usize]) -> Result<Vec<i64>, Error> {
    let forms = among.iter().flat_map(|&at| &ask.words[at].forms);
    let query = column(&quoted(forms), ask.text_only);
    let mut rows = db.prepare(
        "SELECT rowid FROM memory_words WHERE memory_words MATCH ?1 ORDER BY rowid DESC LIMIT ?2",
    )?;
    let rows = rows.query_map(params![query, ask.depth as i64], |row| row.get(0))?;
    Ok(rows.collect::<Result<_, _>>()?)
}

/// `found` plus what each memory shares of the words `left`, where it can count.
fn completed(
    db: &Connection,
    ask: &Ask<'_>,
    mut found: HashMap<i64, Shared>,
    left: &[usize],
) -> Result<HashMap<i64, Shared>, Error> {
    let more: f64 = left.iter().map(|&at| ask.weights[at]).sum();
    found.retain(|_, (weight, words)| (ask.viable)(*weight + more, *words + left.len() as f64));
    let held = terms(db, found.keys().copied(), ask.text_only)?;
    let none = HashSet::new();
    for (id, shared) in &mut found {
        let held = held.get(id).unwrap_or(&none);
        let mut gain = (0.0, 0.0);
        for &at in left {
            let word = &ask.words[at];
            let sure = if held.contains(&word.word) {
                1.0
            } else if word.forms.iter().any(|form| held.contains(form)) {
                NEAR_MATCH
            } else {
                continue;
            };
            gain.0 += ask.weights[at];
            gain.1 += sure;
        }
        shared.0 += gain.0;
        shared.1 += gain.1;
    }
    Ok(found)
}

/// The words of the index that each memory holds: those of its text, and of its topics too.
fn terms(
    db: &Connection,
    ids: impl Iterator<Item = i64>,
    text_only: bool,
) -> Result<HashMap<i64, HashSet<String>>, Error> {
    file::scratch(db)?;
    let topics = if text_only {
        ""
    } else {
        " || char(10) || topics"
    };
    let mut put = db.prepare(&format!(
        "INSERT INTO temp.asked(rowid, words) SELECT id, text{topics} FROM memories WHERE id = ?1"
    ))?;
    for id in ids {
        put.execute([id])?;
    }
    let mut held: HashMap<i64, HashSet<String>> = HashMap::new();
    let mut rows = db.prepare("SELECT term, doc FROM temp.asked_where")?;
    for row in rows.query_map([], |row| Ok((row.get(0)?, row.get(1)?)))? {
        let (term, id) = row?;
        held.entry(id).or_default().insert(term);
    }
    db.execute("DELETE FROM temp.asked", [])?;
    Ok(held)
}
