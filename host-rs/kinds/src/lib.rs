//! What a file is that comes from outside or leaves for others, by its content first and its name second.
//!
//! Programs do not pass: what runs once it is opened, on any system. Scripts and source do, and so does what a
//! runtime reads, as a class of Java. An archive is looked into, one level inside another. What cannot be looked
//! into does not pass either. This tells what a file is, and never what its code is for (ADR 0093).

mod archive;
mod magic;

use std::{
    io::{Cursor, Read, Seek},
    time::{Duration, Instant},
};

use archive::Found;
use jarvis_contracts::{Json, TEXTS};
use magic::Is;

const SAID: Json = TEXTS.at("kinds");
/// How long one file is looked at.
const PATIENCE: Duration = Duration::from_secs(10);
/// How many names a sentence has.
const MOST_TOLD: usize = 5;
const LONGEST_TOLD: usize = 80;

/// Why a file does not pass.
#[derive(Debug, PartialEq, Eq)]
pub enum Refusal {
    /// It is a program, by its name in the texts.
    Program(&'static str),
    /// It holds these programs.
    Holds(Vec<String>),
    Macros,
    /// Nobody without its password sees what it holds.
    Locked,
    /// An archive of a kind that is not read here, by its name in the texts.
    Shut(&'static str),
    Damaged,
    TooMuch,
}

impl Refusal {
    /// What its user is told, with what to do instead.
    pub fn words(&self, name: &str) -> String {
        let say = |words: &str| SAID.at(words).words().replace("{name}", &told(name));
        match self {
            Self::Program(what) => say("program").replace("{what}", what_is(what)),
            Self::Holds(names) => say("holds").replace("{names}", &listed(names)),
            Self::Macros => say("macros"),
            Self::Locked => say("locked"),
            Self::Shut(what) => say("shut").replace("{what}", what_is(what)),
            Self::Damaged => say("damaged"),
            Self::TooMuch => say("too_much"),
        }
    }
}

fn what_is(what: &str) -> &'static str {
    SAID.at("what").at(what).words()
}

/// A name as a sentence has it: without what is not seen, and not too long.
fn told(name: &str) -> String {
    let seen = name.chars().filter(|letter| !letter.is_control());
    let mut name: String = seen.clone().take(LONGEST_TOLD).collect();
    if seen.count() > LONGEST_TOLD {
        name.push('…');
    }
    name
}

/// Some names, and how many more there are.
pub fn listed(names: &[String]) -> String {
    let mut words: Vec<_> = names
        .iter()
        .take(MOST_TOLD)
        .map(|name| told(name))
        .collect();
    if let Some(more) = names.len().checked_sub(MOST_TOLD).filter(|more| *more > 0) {
        words.push(
            SAID.at("more")
                .words()
                .replace("{count}", &more.to_string()),
        );
    }
    words.join(", ")
}

/// A file as it is kept.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Kept {
    /// The archive without the programs in it, or None for a file that stays as it is.
    pub anew: Option<Vec<u8>>,
    /// The programs that are not in it any more, and the archives in it that hold some or are not read here.
    pub left_out: Vec<String>,
}

/// Looks at a file that comes in. An archive loses the programs in it.
///
/// # Errors
///
/// It does not pass.
pub fn keep(name: &str, bytes: &[u8]) -> Result<Kept, Refusal> {
    let ends = Instant::now() + PATIENCE;
    let mut file = Cursor::new(bytes);
    let found = found(name, &mut file, ends)?;
    if found.out.is_empty() {
        return Ok(Kept::default());
    }
    if !found.can_lose {
        return Err(Refusal::Holds(found.names()));
    }
    Ok(Kept {
        anew: Some(archive::without(bytes, &found, ends)?),
        left_out: found.names(),
    })
}

/// Looks at a file that leaves, or whose bytes cannot change.
///
/// # Errors
///
/// It does not pass.
pub fn look(name: &str, file: &mut (impl Read + Seek)) -> Result<(), Refusal> {
    let found = found(name, file, Instant::now() + PATIENCE)?;
    if found.out.is_empty() {
        Ok(())
    } else {
        Err(Refusal::Holds(found.names()))
    }
}

/// Looks at the start and the end of a file alone, and unpacks nothing. An archive does not pass.
///
/// # Errors
///
/// It does not pass.
pub fn glance(name: &str, bytes: &[u8]) -> Result<(), Refusal> {
    match magic::whole(name, &mut Cursor::new(bytes)).map_err(|_| Refusal::Damaged)? {
        Is::Data => Ok(()),
        is => Err(refused(is).unwrap_or(Refusal::Shut("archive"))),
    }
}

/// Why a file of a kind does not pass, unless it does or has to be looked into.
fn refused(is: Is) -> Option<Refusal> {
    match is {
        Is::Program(what) => Some(Refusal::Program(what)),
        Is::Shut(what) => Some(Refusal::Shut(what)),
        Is::Macros => Some(Refusal::Macros),
        Is::Locked => Some(Refusal::Locked),
        Is::Data | Is::Zip | Is::Gzip | Is::Tar => None,
    }
}

fn found(name: &str, file: &mut (impl Read + Seek), ends: Instant) -> Result<Found, Refusal> {
    let is = magic::whole(name, file).map_err(|_| Refusal::Damaged)?;
    match refused(is) {
        Some(refusal) => Err(refusal),
        None => archive::seen(name, is, file, 0, ends),
    }
}

#[cfg(test)]
mod tests;
