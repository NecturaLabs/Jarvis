//! Where a sentence of an answer ends, so speech can start before the whole answer is written.
//!
//! A sentence ends at `.`, `!` or `?` followed by white space, or at a line break. An abbreviation
//! ("Dr.", "a.m."), an initial ("J.") or a list number ("1.") ends none, except "a.m." and "p.m."
//! at the end of a line. The same words as in `jarvis/sentences.py`: both sides run
//! `contracts/cases/sentences.json`.

/// A clause shorter than this is not worth a sound of its own.
const LEAST_CLAUSE: usize = 24;
const ABBREVIATIONS: [&str; 22] = [
    "mr.", "mrs.", "ms.", "dr.", "prof.", "st.", "sr.", "jr.", "vs.", "etc.", "e.g.", "i.e.",
    "approx.", "no.", "fig.", "ft.", "mt.", "inc.", "ltd.", "co.", "a.m.", "p.m.",
];

/// Whether the full stop at the end of `text` ends its sentence.
fn ends(text: &str, line_end: bool) -> bool {
    if !text.ends_with('.') {
        return true;
    }
    let word = text.rsplit(char::is_whitespace).next().unwrap_or_default();
    let word = word.to_lowercase();
    let word = word.trim_start_matches(['(', '"', '\'']);
    if ABBREVIATIONS.contains(&word) {
        return line_end && matches!(word, "a.m." | "p.m.");
    }
    let stem = word.trim_end_matches('.');
    let mut letters = stem.chars();
    let single = letters.next().is_some_and(char::is_alphabetic) && letters.next().is_none();
    let number = !stem.is_empty() && stem.chars().all(char::is_numeric);
    !(number || single)
}

/// Where the first whole sentence from `start` on ends. It is whole only once the white space
/// after it has arrived, so a growing answer never splits "3." from ".5".
pub fn sentence_end(text: &str, start: usize) -> Option<usize> {
    let mut from = start;
    while let Some(at) = text[from..].find(char::is_whitespace) {
        let at = from + at;
        let gap = &text[at..];
        let gap = &gap[..gap.len() - gap.trim_start().len()];
        let stopped = text[..at].ends_with(['.', '!', '?']);
        if stopped || gap.contains('\n') {
            // Spaces before a line break are not the sentence's.
            let end = text[..at].trim_end().len();
            if end > start
                && !text[start..end].trim().is_empty()
                && ends(&text[..end], gap.contains('\n'))
            {
                return Some(end);
            }
        }
        from = at + gap.len();
    }
    None
}

/// Whether a dash after `text` may be a minus: a figure, a bracket or a lone letter before it.
fn term(text: &str) -> bool {
    let text = text.trim_end().trim_end_matches(['*', '_', '`']);
    let mut back = text.chars().rev();
    match back.next() {
        Some(c) if c == ')' || c.is_numeric() => true,
        Some(c) if c.is_ascii_alphabetic() => !back.next().is_some_and(|c| c.is_ascii_alphabetic()),
        _ => false,
    }
}

/// Where the first clause from `start` on ends, its mark included: a comma, semicolon or colon
/// with space after it, or a dash that sets off a clause. Not after a digit, in brackets or in
/// quotes. A long first sentence is spoken from here, so the first words come sooner.
pub fn first_clause_end(text: &str, start: usize) -> Option<usize> {
    // Counted on the way, since a model may write for long without a mark that ends a clause.
    let (mut length, mut trimmed, mut figure) = (0, 0, false);
    let (mut round, mut square, mut curly, mut straight) = (0i32, 0i32, 0i32, false);
    text[start..].char_indices().find_map(|(at, mark)| {
        let long = trimmed + 1 >= LEAST_CLAUSE;
        let ends = long && !figure && round <= 0 && square <= 0 && curly <= 0 && !straight;
        if length > 0 || !mark.is_whitespace() {
            length += 1;
        }
        if !mark.is_whitespace() {
            (trimmed, figure) = (length, mark.is_numeric());
        }
        match mark {
            '(' => round += 1,
            ')' => round -= 1,
            '[' => square += 1,
            ']' => square -= 1,
            '“' => curly += 1,
            '”' => curly -= 1,
            '"' => straight = !straight,
            _ => {}
        }
        if !ends || !matches!(mark, ',' | ';' | ':' | '—' | '–') {
            return None;
        }
        let at = start + at;
        let end = at + mark.len_utf8();
        let before = &text[start..at];
        let rest = &text[end..];
        let spaced = rest.starts_with(char::is_whitespace);
        let word = rest.trim_start().starts_with(char::is_alphabetic);
        let sets_off = match mark {
            ',' | ';' | ':' => spaced,
            '—' => word,
            '–' => spaced && word && text[..at].ends_with(char::is_whitespace) && !term(before),
            _ => false,
        };
        sets_off.then_some(end)
    })
}

/// Copies kept of a sentence or group that an answer ended in, the sentences in the longest group
/// that counts, and its least characters: "Ha." and "No." may come back on purpose.
const COPIES: usize = 4;
const GROUP: usize = 12;
const LEAST_GROUP: usize = 8;

/// Where an answer that ends in more than four copies in a row of a sentence, or of a group of
/// them, begins the first copy too many. The last copy may be cut in the middle. A song's refrain
/// counts only while nothing new follows it, so ask this of an answer that the length limit cut,
/// or before saying one that is still being written.
pub fn looped_at(text: &str) -> Option<usize> {
    let whole = format!("{text} ");
    let key = |words: &str| {
        let words: Vec<_> = words.split_whitespace().collect();
        words.join(" ").to_lowercase()
    };
    let (mut keys, mut starts, mut from) = (vec![], vec![], 0);
    while let Some(end) = sentence_end(&whole, from) {
        keys.push(key(&whole[from..end]));
        starts.push(from);
        from = end;
    }
    let rest = key(&whole[from..]);
    if !rest.is_empty() {
        keys.push(rest);
        starts.push(from);
    }
    let (size, begin) = tail_run(&keys)?;
    Some(whole[..starts[begin + COPIES * size]].trim_end().len())
}

/// The size and the first index of the run of copies at the end, the smallest group first.
fn tail_run(keys: &[String]) -> Option<(usize, usize)> {
    let last = keys.len().checked_sub(1)?;
    (1..=GROUP.min(keys.len() / (COPIES + 1))).find_map(|size| {
        let same = |back: &usize| {
            let (one, earlier) = (&keys[last - back], &keys[last - back - size]);
            one == earlier || *back == 0 && !one.is_empty() && earlier.starts_with(one.as_str())
        };
        let copied = (0..=last - size).take_while(same).count();
        let begin = last + 1 - copied - size;
        let group: usize = keys[begin..begin + size]
            .iter()
            .map(|key| key.chars().count())
            .sum();
        (copied > (COPIES - 1) * size && group >= LEAST_GROUP).then_some((size, begin))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn an_answer_is_cut_where_the_shared_cases_say() {
        let cases = include_str!("../../../contracts/cases/sentences.json");
        let cases: Value = serde_json::from_str(cases).unwrap();
        for case in cases["sentences"].as_array().unwrap() {
            let text = case["text"].as_str().unwrap();
            let (mut pieces, mut from) = (vec![], 0);
            while let Some(end) = sentence_end(text, from) {
                pieces.push(text[from..end].trim());
                from = end;
            }
            assert_eq!(Value::from(pieces), case["whole"], "{text:?}");
        }
        for case in cases["clauses"].as_array().unwrap() {
            let text = case["text"].as_str().unwrap();
            let clause = first_clause_end(text, 0).map(|end| &text[..end]);
            assert_eq!(Value::from(clause), case["first"], "{text:?}");
        }
        for case in cases["loops"].as_array().unwrap() {
            let text = case["text"].as_str().unwrap();
            let kept = looped_at(text).map(|at| &text[..at]);
            assert_eq!(Value::from(kept), case["kept"], "{text:?}");
        }
    }
}
