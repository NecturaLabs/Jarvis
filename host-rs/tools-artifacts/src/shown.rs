//! What the model is shown of an artifact, in parts where it is too long for one result.

use std::io;

use jarvis_reports::{Report, read};
use jarvis_tools_web::text::{cut_inert, inert_chars};
use serde::{Deserialize, Serialize};
use serde_json::{Serializer, Value, json, ser::Formatter};

use crate::{
    changes::{Asked, stamp, words},
    failed::{Failed, say},
    files::Files,
    is_page,
};

/// Characters that a result may have around what is shown.
const AROUND: usize = 200;
/// Characters shown at a time, however little room there is.
const LEAST: usize = 200;

/// What the model got whole of one version: each a section ("": the rest) and its part, 0 for all.
#[derive(Default, Deserialize)]
pub struct Known {
    pub version: String,
    pub parts: Vec<(String, usize)>,
}

/// An artifact in parts that fit a result: a report by section, "" its frame. Any other text is "".
pub struct Pieces(Vec<(String, Vec<String>)>);

impl Pieces {
    fn of_text(text: &str, room: usize) -> Self {
        Self(vec![(String::new(), cut(text, inside(room)))])
    }

    pub fn of_report(report: &Report, room: usize) -> Self {
        let mut frame = json!(report);
        frame["sections"] = report
            .sections
            .iter()
            .map(|one| {
                let characters = one.content.chars().count();
                json!({"name": one.name, "icon": one.icon, "characters": characters})
            })
            .collect();
        let mut pieces = vec![(String::new(), cut(&python_json(&frame), inside(room)))];
        for one in &report.sections {
            pieces.push((one.name.clone(), cut(&one.content, inside(room))));
        }
        Self(pieces)
    }

    fn at(&self, name: &str) -> Option<&[String]> {
        let found = self.0.iter().find(|(known, _)| known == name);
        found.map(|(_, pieces)| &pieces[..])
    }

    /// Whether all parts of a section are among `got`.
    pub fn is_whole(&self, name: &str, got: &[(String, usize)]) -> bool {
        let has = |part| got.iter().any(|(known, one)| known == name && *one == part);
        let parts = self.at(name).map_or(0, <[_]>::len);
        parts > 0 && (has(0) || (1..=parts).all(has))
    }
}

/// Shows one artifact: the fields of a report or plan, or its text.
pub fn one(files: &Files<'_>, args: &Asked, room: usize) -> Result<Value, Failed> {
    let text = files.read(words(args, "path"))?;
    let report = is_page(words(args, "path"))
        .then(|| read(&text).ok())
        .flatten();
    let (pieces, whole) = match &report {
        Some(report) => (Pieces::of_report(report, room), python_json(report)),
        None => (Pieces::of_text(&text, room), text.clone()),
    };
    let version = stamp(&text);
    let counts: Vec<_> = pieces
        .0
        .iter()
        .map(|(name, all)| (name, all.len()))
        .collect();
    let is_part = args.contains_key("section") || args.contains_key("part");
    if !is_part && inert_chars(&whole) <= inside(room) {
        let got: Vec<_> = pieces.0.iter().map(|(name, _)| (name, 0)).collect();
        return Ok(json!({
            "text": whole, "note": "", "version": version, "got": got, "counts": counts,
        }));
    }
    let name = words(args, "section");
    let part = args.get("part").and_then(Value::as_u64).unwrap_or(1);
    let part = usize::try_from(part).unwrap_or(usize::MAX);
    let Some(parts) = pieces.at(name) else {
        return Err(Failed::new(say("no_section", &[])));
    };
    let count = parts.len().to_string();
    let Some(shown) = part.checked_sub(1).and_then(|at| parts.get(at)) else {
        return Err(Failed::new(say("parts", &[("count", &count)])));
    };
    let mut note = say("part", &[("part", &part.to_string()), ("count", &count)]);
    if report.is_some() && name.is_empty() {
        note = format!("{note} {}", say("too_long", &[]));
    }
    Ok(json!({
        "text": shown, "note": note, "version": version, "got": [(name, part)], "counts": counts,
    }))
}

fn inside(room: usize) -> usize {
    room.saturating_sub(AROUND).max(LEAST)
}

fn cut(mut text: &str, room: usize) -> Vec<String> {
    let mut pieces = Vec::new();
    while pieces.is_empty() || !text.is_empty() {
        let piece = cut_inert(text, room);
        pieces.push(piece.to_owned());
        text = &text[piece.len()..];
    }
    pieces
}

/// JSON with a space after each comma and colon, as Python writes it.
pub fn python_json(value: &impl Serialize) -> String {
    struct Spaced;
    impl Formatter for Spaced {
        fn begin_array_value<W: ?Sized + io::Write>(
            &mut self,
            writer: &mut W,
            first: bool,
        ) -> io::Result<()> {
            writer.write_all(if first { b"" } else { b", " })
        }
        fn begin_object_key<W: ?Sized + io::Write>(
            &mut self,
            writer: &mut W,
            first: bool,
        ) -> io::Result<()> {
            self.begin_array_value(writer, first)
        }
        fn begin_object_value<W: ?Sized + io::Write>(&mut self, writer: &mut W) -> io::Result<()> {
            writer.write_all(b": ")
        }
    }
    let mut written = Vec::new();
    let done = value.serialize(&mut Serializer::with_formatter(&mut written, Spaced));
    debug_assert!(done.is_ok(), "these have names for keys");
    String::from_utf8(written).unwrap_or_default()
}
