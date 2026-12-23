//! How alike two names are, as Python's `difflib` tells it, down to the last bit.

use std::collections::HashMap;

/// From this length on, `SequenceMatcher` leaves out what the second text repeats most.
const POPULAR_FROM: usize = 200;

/// `SequenceMatcher(None, a, b).ratio()`, or 0 when one of them is empty.
pub fn ratio(a: &str, b: &str) -> f64 {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    share(matched(&a, &b), a.len() + b.len())
}

/// What `ratio` gives for this many characters in common, of those of both texts.
#[expect(
    clippy::cast_precision_loss,
    reason = "a name is far shorter than 2^52"
)]
pub fn share(matched: usize, both: usize) -> f64 {
    if matched == 0 {
        return 0.0;
    }
    2.0 * matched as f64 / both as f64
}

/// How many characters two texts have in common: the longest run, and then the same on both sides of it.
pub fn matched(a: &[char], b: &[char]) -> usize {
    let mut places: HashMap<char, Vec<usize>> = HashMap::new();
    for (at, c) in b.iter().enumerate() {
        places.entry(*c).or_default().push(at);
    }
    if b.len() >= POPULAR_FROM {
        let most = b.len() / 100 + 1;
        places.retain(|_, at| at.len() <= most);
    }
    let mut matched = 0;
    let mut left = vec![(0, a.len(), 0, b.len())];
    while let Some((a_from, a_to, b_from, b_to)) = left.pop() {
        let (at_a, at_b, size) = longest(a, b, &places, (a_from, a_to, b_from, b_to));
        if size > 0 {
            matched += size;
            left.push((a_from, at_a, b_from, at_b));
            left.push((at_a + size, a_to, at_b + size, b_to));
        }
    }
    matched
}

/// The longest run both have within the bounds, the first of them in `a` and then in `b`.
fn longest(
    a: &[char],
    b: &[char],
    places: &HashMap<char, Vec<usize>>,
    (a_from, a_to, b_from, b_to): (usize, usize, usize, usize),
) -> (usize, usize, usize) {
    let (mut at_a, mut at_b, mut size) = (a_from, b_from, 0);
    let mut lengths: HashMap<usize, usize> = HashMap::new();
    for (i, c) in a.iter().enumerate().take(a_to).skip(a_from) {
        let mut now = HashMap::new();
        for &j in places.get(c).map_or(&[][..], Vec::as_slice) {
            if j < b_from {
                continue;
            }
            if j >= b_to {
                break;
            }
            let before = j.checked_sub(1).and_then(|j| lengths.get(&j));
            let length = before.copied().unwrap_or(0) + 1;
            now.insert(j, length);
            if length > size {
                (at_a, at_b, size) = (i + 1 - length, j + 1 - length, length);
            }
        }
        lengths = now;
    }
    // What was left out as too common still makes a run longer.
    while at_a > a_from && at_b > b_from && a[at_a - 1] == b[at_b - 1] {
        (at_a, at_b, size) = (at_a - 1, at_b - 1, size + 1);
    }
    while at_a + size < a_to && at_b + size < b_to && a[at_a + size] == b[at_b + size] {
        size += 1;
    }
    (at_a, at_b, size)
}
