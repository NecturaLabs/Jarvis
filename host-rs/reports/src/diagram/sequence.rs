//! Sequence diagrams: who says what to whom, from top to bottom.

use std::{collections::HashMap, fmt::Write as _};

use super::{Drawing, LETTER, at, head, rect, text, uncommented, words};
use crate::html::cut;

const MOST_PEOPLE: usize = 12;
const MOST_STEPS: usize = 80;
const LONGEST_NAME: usize = 60;
const LONGEST_WORDS: usize = 200;
const PAD: f64 = 16.0;
const HEAD: f64 = 38.0;
const ROW: f64 = 42.0;
const SMALL: f64 = 6.6;

struct Person {
    name: String,
    is_actor: bool,
}

enum Step {
    Says {
        from: usize,
        to: usize,
        words: String,
        is_answer: bool,
        /// Nobody waits for it, or it gets lost.
        end: Tip,
        both: bool,
    },
    Note {
        first: usize,
        last: usize,
        side: Side,
        words: String,
    },
    /// `loop`, `alt` and the like begin a part, and `else` the next of the same.
    Part(String),
    End,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Tip {
    Head,
    None,
    Cross,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Side {
    Over,
    Left,
    Right,
}

#[derive(Default)]
pub struct Talk {
    people: Vec<Person>,
    known: HashMap<String, usize>,
    steps: Vec<Step>,
}

/// With those that contain another one before it.
const ARROWS: [(&str, bool, Tip, bool); 10] = [
    ("<<-->>", true, Tip::Head, true),
    ("<<->>", false, Tip::Head, true),
    ("-->>", true, Tip::Head, false),
    ("->>", false, Tip::Head, false),
    ("-->", true, Tip::None, false),
    ("->", false, Tip::None, false),
    ("--x", true, Tip::Cross, false),
    ("-x", false, Tip::Cross, false),
    ("--)", true, Tip::Head, false),
    ("-)", false, Tip::Head, false),
];
const PARTS: [&str; 9] = [
    "loop", "alt", "else", "opt", "par", "and", "critical", "option", "break",
];
/// They change how a diagram looks, and say nothing by themselves.
const LOOKS: [&str; 9] = [
    "autonumber",
    "activate",
    "deactivate",
    "create",
    "destroy",
    "accTitle",
    "accDescr",
    "links",
    "link",
];

pub fn read<'a>(lines: impl Iterator<Item = &'a str>) -> Option<Talk> {
    let mut talk = Talk::default();
    let mut open = 0_usize;
    for line in lines {
        let line = uncommented(line).trim_end_matches(';');
        let (word, rest) = line.split_once([' ', '\t', ':']).unwrap_or((line, ""));
        let rest = rest.trim();
        let is = |other: &str| word.eq_ignore_ascii_case(other);
        if talk.steps.len() >= MOST_STEPS {
            return None;
        }
        if is("participant") || is("actor") {
            let (id, name) = rest.split_once(" as ").unwrap_or((rest, rest));
            let person = talk.person(id)?;
            talk.people[person].name = short(name, LONGEST_NAME)?;
            talk.people[person].is_actor = is("actor");
        } else if is("create") && !rest.is_empty() {
            let (_, id) = rest.split_once(' ')?;
            let (id, name) = id.split_once(" as ").unwrap_or((id, id));
            let person = talk.person(id)?;
            talk.people[person].name = short(name, LONGEST_NAME)?;
        } else if LOOKS.iter().any(|look| is(look)) {
        } else if is("title") {
            talk.steps
                .insert(0, Step::Part(short(rest, LONGEST_WORDS)?));
            talk.steps.insert(1, Step::End);
        } else if is("end") && rest.is_empty() {
            open = open.checked_sub(1)?;
            talk.steps.push(Step::End);
        } else if is("box") || is("rect") {
            // A colour behind some of it.
            open += 1;
        } else if PARTS.iter().any(|part| is(part)) {
            open += usize::from(!["else", "and", "option"].iter().any(|next| is(next)));
            let what = short(rest, LONGEST_WORDS)?;
            let word = word.to_ascii_lowercase();
            talk.steps.push(Step::Part(if what.is_empty() {
                word
            } else {
                format!("{word}: {what}")
            }));
        } else if is("note") {
            let note = talk.note(rest)?;
            talk.steps.push(note);
        } else {
            let said = talk.message(line)?;
            talk.steps.push(said);
        }
    }
    // An end draws nothing, and so do two parts with nothing said.
    let says = |step: &Step| matches!(step, Step::Says { .. } | Step::Note { .. });
    (open == 0 && talk.steps.iter().any(says)).then(|| {
        talk.steps.retain(|step| !matches!(step, Step::End));
        talk
    })
}

fn short(text: &str, most: usize) -> Option<String> {
    let text = words(text).replace('\n', " ");
    (text.chars().count() <= most).then_some(text)
}

impl Talk {
    fn person(&mut self, id: &str) -> Option<usize> {
        let id = id.trim().trim_matches('"');
        if let Some(&at) = self.known.get(id) {
            return Some(at);
        }
        if id.is_empty() || self.people.len() == MOST_PEOPLE || id.chars().count() > LONGEST_NAME {
            return None;
        }
        self.known.insert(id.to_owned(), self.people.len());
        self.people.push(Person {
            name: words(id).replace('\n', " "),
            is_actor: false,
        });
        Some(self.people.len() - 1)
    }

    fn message(&mut self, line: &str) -> Option<Step> {
        let (head, said) = line.split_once(':').unwrap_or((line, ""));
        // Those with a `>` first: a name such as `app-xy` also holds `-x`.
        let found = ARROWS
            .iter()
            .find_map(|arrow| Some((head.find(arrow.0)?, arrow)));
        let (at, (arrow, is_answer, end, both)) = found?;
        let to = head[at + arrow.len()..].trim_start();
        Some(Step::Says {
            from: self.person(&head[..at])?,
            to: self.person(to.trim_start_matches(['+', '-']))?,
            words: short(said, LONGEST_WORDS)?,
            is_answer: *is_answer,
            end: *end,
            both: *both,
        })
    }

    fn note(&mut self, rest: &str) -> Option<Step> {
        let (place, said) = rest.split_once(':')?;
        let place = place.trim();
        let begins = |start: &str| {
            let is_it = place.get(..start.len())?.eq_ignore_ascii_case(start);
            is_it.then(|| &place[start.len()..])
        };
        let sides = [
            ("over ", Side::Over),
            ("left of ", Side::Left),
            ("right of ", Side::Right),
        ];
        let (whom, side) = sides
            .into_iter()
            .find_map(|(start, side)| Some((begins(start)?, side)))?;
        let mut people = Vec::new();
        for id in whom.split(',') {
            people.push(self.person(id)?);
        }
        Some(Step::Note {
            first: *people.iter().min()?,
            last: *people.iter().max()?,
            side,
            words: short(said, LONGEST_WORDS)?,
        })
    }

    /// How far the people stand apart: far enough for most of what they say to their neighbours.
    fn apart(&self) -> f64 {
        let names = self
            .people
            .iter()
            .map(|one| one.name.chars().count() as f64 * LETTER + 40.0);
        let said = self.steps.iter().map(|step| match step {
            Step::Says {
                from, to, words, ..
            } if from != to => {
                (words.chars().count() as f64 * SMALL + 30.0) / from.abs_diff(*to) as f64
            }
            _ => 0.0,
        });
        names.chain(said).fold(132.0, f64::max).min(260.0)
    }

    fn about(&self) -> String {
        let name = |at: usize| &*self.people[at].name;
        let said = self.steps.iter().filter_map(|step| match step {
            Step::Says {
                from, to, words, ..
            } => Some(format!("{} to {}: {words}", name(*from), name(*to))),
            Step::Note { words, .. } => Some(format!("Note: {words}")),
            Step::Part(what) => Some(what.clone()),
            Step::End => None,
        });
        format!("Sequence diagram: {}", said.collect::<Vec<_>>().join("; "))
    }
}

/// Words that fit `room`, cut with a sign that something is missing.
fn fitting(words: &str, room: f64) -> String {
    cut(words, ((room / SMALL) as usize).max(6))
}

pub fn draw(talk: &Talk) -> Option<Drawing> {
    let apart = talk.apart();
    let place = |person: usize| PAD + apart * (person as f64 + 0.5);
    let right = PAD + apart * talk.people.len() as f64;
    // What somebody says to themselves, and a note beside the last one, stand past them.
    let past = talk.steps.iter().map(|step| match step {
        Step::Says {
            from, to, words, ..
        } if from == to => place(*from) + 60.0 + words.chars().count() as f64 * SMALL,
        Step::Note {
            last,
            side: Side::Right,
            words,
            ..
        } => place(*last) + 12.0 + note_width(words),
        _ => 0.0,
    });
    let width = past.fold(right.max(304.0), f64::max) + PAD;
    let top = PAD + HEAD + 14.0;
    let bottom = top + talk.steps.len() as f64 * ROW + 8.0;
    let mut svg = String::new();
    // A note left of the first one needs its room there.
    let before = talk.steps.iter().map(|step| match step {
        Step::Note {
            first,
            side: Side::Left,
            words,
            ..
        } => PAD + 12.0 + note_width(words) - place(*first),
        Step::Note {
            first,
            last,
            side: Side::Over,
            words,
        } => PAD + note_width(words) / 2.0 - (place(*first) + place(*last)) / 2.0,
        _ => 0.0,
    });
    let before = before.fold(0.0, f64::max);
    let _ = write!(svg, "<g transform=\"translate({} 0)\">", at(before));
    for (index, person) in talk.people.iter().enumerate() {
        let x = place(index);
        let _ = write!(
            svg,
            "<path class=\"life\" d=\"M{0},{1} V{2}\"></path>",
            at(x),
            at(PAD + HEAD),
            at(bottom)
        );
        let name = cut(&person.name, ((apart - 34.0) / LETTER) as usize);
        let wide = (name.chars().count() as f64 * LETTER + 24.0).max(76.0);
        let round = if person.is_actor { HEAD / 2.0 } else { 8.0 };
        for y in [PAD, bottom] {
            rect(&mut svg, "node", [x - wide / 2.0, y, wide, HEAD], round);
            text(&mut svg, "name", x, y + HEAD / 2.0, &[&name]);
        }
    }
    for (row, step) in talk.steps.iter().enumerate() {
        let y = top + (row as f64 + 0.5) * ROW;
        match step {
            Step::Says { from, to, .. } if from == to => itself(&mut svg, place(*from), y, step),
            Step::Says { from, to, .. } => says(&mut svg, place(*from), place(*to), y, step),
            Step::Note {
                first,
                last,
                side,
                words,
            } => {
                let wide = note_width(words);
                let middle = match side {
                    Side::Over => (place(*first) + place(*last)) / 2.0,
                    Side::Left => place(*first) - 12.0 - wide / 2.0,
                    Side::Right => place(*last) + 12.0 + wide / 2.0,
                };
                rect(
                    &mut svg,
                    "note",
                    [middle - wide / 2.0, y - 13.0, wide, 26.0],
                    7.0,
                );
                text(
                    &mut svg,
                    "small",
                    middle,
                    y,
                    &[&fitting(words, wide - 12.0)],
                );
            }
            Step::Part(what) => {
                let _ = write!(
                    svg,
                    "<path class=\"part\" d=\"M{},{y} H{}\"></path>",
                    at(PAD),
                    at(width - PAD),
                    y = at(y)
                );
                let what = fitting(what, (width - PAD * 4.0).min(420.0));
                let wide = what.chars().count() as f64 * 6.9 + 20.0;
                rect(&mut svg, "tag", [PAD + 6.0, y - 11.0, wide, 22.0], 6.0);
                text(&mut svg, "title", PAD + 16.0, y, &[&what]);
            }
            Step::End => {}
        }
    }
    svg.push_str("</g>");
    Some(Drawing {
        kind: "Sequence diagram",
        about: talk.about(),
        svg,
        width: width + before,
        height: bottom + HEAD + PAD,
    })
}

fn note_width(words: &str) -> f64 {
    (words.chars().count() as f64 * SMALL + 24.0).clamp(90.0, 420.0)
}

fn line(is_answer: bool) -> &'static str {
    if is_answer { "said dashed" } else { "said" }
}

fn tip(svg: &mut String, end: Tip, (x, y): (f64, f64), way: f64) {
    match end {
        Tip::Head => head(svg, "point", (x, y), (way, 0.0)),
        Tip::Cross => {
            let (a, b) = (at(x - way * 8.0 - 4.0), at(x - way * 8.0 + 4.0));
            let (c, d) = (at(y - 4.0), at(y + 4.0));
            let _ = write!(
                svg,
                "<path class=\"said\" d=\"M{a},{c} L{b},{d} M{b},{c} L{a},{d}\"></path>"
            );
        }
        Tip::None => {}
    }
}

fn says(svg: &mut String, from: f64, to: f64, y: f64, step: &Step) {
    let Step::Says {
        words,
        is_answer,
        end,
        both,
        ..
    } = step
    else {
        return;
    };
    let way = if to > from { 1.0 } else { -1.0 };
    let below = y + 6.0;
    let _ = write!(
        svg,
        "<path class=\"{}\" d=\"M{},{below} H{}\"></path>",
        line(*is_answer),
        at(from),
        at(to),
        below = at(below)
    );
    tip(svg, *end, (to, below), way);
    if *both {
        tip(svg, *end, (from, below), -way);
    }
    let words = fitting(words, (to - from).abs() - 16.0);
    text(svg, "small", (from + to) / 2.0, y - 5.0, &[&words]);
}

/// What somebody says to themselves goes out and comes back.
fn itself(svg: &mut String, x: f64, y: f64, step: &Step) {
    let Step::Says {
        words,
        is_answer,
        end,
        ..
    } = step
    else {
        return;
    };
    let _ = write!(
        svg,
        "<path class=\"{}\" d=\"M{x},{} H{} V{} H{x}\"></path>",
        line(*is_answer),
        at(y - 8.0),
        at(x + 34.0),
        at(y + 10.0),
        x = at(x)
    );
    tip(svg, *end, (x, y + 10.0), -1.0);
    text(svg, "small start", x + 42.0, y + 1.0, &[words]);
}
