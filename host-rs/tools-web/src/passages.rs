//! The parts of a long page that best match a search, so that the model reads those and not its start.
//!
//! The page's paragraphs are ranked with BM25 (Robertson and Zaragoza, "The Probabilistic Relevance
//! Framework: BM25 and Beyond", 2009), counted over the page's own paragraphs. The best stay in the
//! page's order, behind a short first one, until the room is used.

use jarvis_system::names::folded;

use crate::text::{in_word, strip};

const K1: f64 = 1.5;
const B: f64 = 0.75;
/// Stands where paragraphs were left out.
const GAP: &str = "[…]";
/// The first paragraph is kept when it takes no more than this share of the room: a page's lead often
/// says what the rest is about.
const LEAD_SHARE: f64 = 0.25;
/// Shorter words match everything and say nothing.
const LEAST_WORD: usize = 2;

/// Calls `each` with every word of a folded text.
fn words<'a>(text: &'a str, mut each: impl FnMut(&'a str)) {
    for word in text.split(|c| !in_word(c)) {
        if word.len() >= LEAST_WORD && (word.is_ascii() || word.chars().nth(1).is_some()) {
            each(word);
        }
    }
}

struct Paragraph<'a> {
    text: &'a str,
    /// Its words, and how often it has each wanted one, in the order it first has them.
    length: usize,
    counts: Vec<(usize, u32)>,
}

impl<'a> Paragraph<'a> {
    fn read(text: &'a str, wanted: &[&str]) -> Self {
        let (mut length, mut counts) = (0, Vec::<(usize, u32)>::new());
        // Folding changes the case of plain letters only, so plain text needs no copy.
        let is_plain = text.is_ascii();
        let mut each = |word: &str| {
            length += 1;
            let same = |one: &&str| {
                one.len() == word.len()
                    && if is_plain {
                        one.eq_ignore_ascii_case(word)
                    } else {
                        *one == word
                    }
            };
            let Some(which) = wanted.iter().position(same) else {
                return;
            };
            match counts.iter_mut().find(|(known, _)| *known == which) {
                Some((_, count)) => *count += 1,
                None => counts.push((which, 1)),
            }
        };
        if is_plain {
            words(text, &mut each);
        } else {
            words(&folded(text), &mut each);
        }
        Self {
            text,
            length,
            counts,
        }
    }
}

/// `sum` of Python, which carries what each step rounds off: two paragraphs that differ only in that
/// must come in the same order.
fn sum(parts: impl Iterator<Item = f64>) -> f64 {
    let (mut high, mut low) = (0.0_f64, 0.0_f64);
    for part in parts {
        let next = high + part;
        low += if high.abs() >= part.abs() {
            (high - next) + part
        } else {
            (part - next) + high
        };
        high = next;
    }
    high + low
}

#[expect(clippy::cast_precision_loss, reason = "a page has far fewer words")]
fn float(count: usize) -> f64 {
    count as f64
}

fn scores(paragraphs: &[Paragraph<'_>], wanted: usize) -> Vec<f64> {
    let count = float(paragraphs.len());
    let words: usize = paragraphs.iter().map(|one| one.length).sum();
    let average = Some(float(words) / count).filter(|average| *average > 0.0);
    let average = average.unwrap_or(1.0);
    let mut holding = vec![0; wanted];
    for (which, _) in paragraphs.iter().flat_map(|one| &one.counts) {
        holding[*which] += 1;
    }
    let weights: Vec<f64> = holding
        .into_iter()
        .map(|held| (1.0 + (count - float(held) + 0.5) / (float(held) + 0.5)).ln())
        .collect();
    let score = |one: &Paragraph<'_>| {
        let norm = K1 * (1.0 - B + B * float(one.length) / average);
        sum(one.counts.iter().map(|&(which, count)| {
            let count = f64::from(count);
            weights[which] * count * (K1 + 1.0) / (count + norm)
        }))
    };
    paragraphs.iter().map(score).collect()
}

/// `text` cut to `room` characters by its paragraphs that best match `query`, or `None` when it stays
/// as it is: it fits, `query` has no word to look for, or no paragraph that fits has one.
pub fn best(text: &str, query: &str, room: usize) -> Option<String> {
    if text.len() <= room || text.chars().nth(room).is_none() {
        return None;
    }
    let query = folded(query);
    let mut wanted: Vec<&str> = Vec::new();
    words(&query, |word| {
        if !wanted.contains(&word) {
            wanted.push(word);
        }
    });
    if wanted.is_empty() {
        return None;
    }
    let paragraphs: Vec<_> = text
        .split('\n')
        .map(strip)
        .filter(|text| !text.is_empty())
        .map(|text| Paragraph::read(text, &wanted))
        .collect();
    if paragraphs.len() < 2 {
        return None; // nothing to choose from
    }
    let scores = scores(&paragraphs, wanted.len());
    let kept = chosen(&paragraphs, &scores, room);
    // Not even the best paragraph fits: the start is as good a cut as any.
    kept[1..]
        .contains(&true)
        .then(|| joined(&paragraphs, &kept))
}

/// Which are kept: the lead when it is short, then the best that still fit.
fn chosen(paragraphs: &[Paragraph<'_>], scores: &[f64], room: usize) -> Vec<bool> {
    let mut kept = vec![false; paragraphs.len()];
    let mut used = 0;
    let lead = paragraphs[0].text.chars().count();
    if float(lead) <= float(room) * LEAD_SHARE {
        kept[0] = true;
        used = lead + 1;
    }
    let mut order: Vec<usize> = (0..scores.len()).filter(|&at| scores[at] > 0.0).collect();
    order.sort_by(|&a, &b| scores[b].total_cmp(&scores[a])); // those of one score as they stand
    let around = GAP.chars().count() + 2;
    for at in order {
        if kept[at] {
            continue;
        }
        let size = paragraphs[at].text.chars().count() + around;
        if used + size <= room {
            kept[at] = true;
            used += size;
        }
    }
    kept
}

fn joined(paragraphs: &[Paragraph<'_>], kept: &[bool]) -> String {
    let mut parts = Vec::new();
    let mut before = true;
    for (paragraph, &is_kept) in paragraphs.iter().zip(kept) {
        if is_kept {
            if !before {
                parts.push(GAP);
            }
            parts.push(paragraph.text);
        }
        before = is_kept;
    }
    if !before {
        parts.push(GAP);
    }
    parts.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_page_that_fits_or_has_none_of_the_words_stays_whole() {
        let page = "The pier opens at dawn.\nHerons nest there.";
        assert_eq!(best(page, "herons", 1000), None);
        assert_eq!(best(page, "submarines", 30), None);
        assert_eq!(best(page, "a . !", 30), None);
        assert_eq!(best("Herons nest on the long pier", "herons", 10), None);
    }

    #[test]
    fn the_best_paragraphs_stay_in_order_with_what_is_left_out_marked() {
        let filler = "Boats come and go with the tide all day long.";
        let page = format!(
            "The pier.\n{filler}\n\n{filler}\nHERONS nest in Straße nine.\n{filler}\nTwo herons fish."
        );
        assert_eq!(
            best(&page, "herons STRASSE", 70).unwrap(),
            "The pier.\n[…]\nHERONS nest in Straße nine.\n[…]\nTwo herons fish."
        );
        assert_eq!(
            best(&page, "nest", 60).unwrap(),
            "The pier.\n[…]\nHERONS nest in Straße nine.\n[…]"
        );
    }

    #[test]
    fn a_sum_keeps_what_each_step_rounds_off() {
        assert_eq!(sum([1.0, 1e100, 1.0, -1e100].into_iter()), 2.0);
        assert_eq!(sum(std::iter::repeat_n(0.1, 10)), 1.0);
    }
}
