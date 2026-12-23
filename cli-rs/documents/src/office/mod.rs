//! Parse only the supported XML parts. No Office process, templates, macros,
//! external resources, or formula evaluation.
mod excel;
mod word;
mod xml;

use crate::{
    Action, Change, Create, MARKER, MAX_BYTES, Result,
    matches::{Counts, Field, RULES, Sought},
    require,
};
use jarvis_contracts::TEXTS;
use regex::Regex;
use std::{
    collections::BTreeMap,
    fmt::Write as _,
    io::{Cursor, Read, Write},
    ops::Range,
    sync::LazyLock,
};
use xml::{Node, REL, W, X, escape};
use zip::{ZipArchive, ZipWriter, write::SimpleFileOptions};

type Parts = BTreeMap<String, Node>;
const MAX_SPAN: usize = 32768;
const MAX_NODES: u32 = 300_000;
static COMMON: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:core|app|custom)\.xml)$")
        .unwrap()
});
static WORD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r"^word/(?:_rels/document\.xml\.rels|(?:document|styles(?:WithEffects)?|settings|webSettings|fontTable|theme/theme[0-9]+|numbering|header[0-9]+|footer[0-9]+|footnotes|endnotes|comments)\.xml)$").unwrap()
});
static BOOK: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r"^xl/(?:_rels/workbook\.xml\.rels|(?:workbook|styles|sharedStrings|theme/theme[0-9]+|worksheets/sheet[0-9]+|comments[0-9]+|comments/comment[0-9]+)\.xml)$").unwrap()
});

fn load(data: &[u8], ext: &str) -> Result<Parts> {
    let mut archive = ZipArchive::new(Cursor::new(data))?;
    require(archive.len() <= 256 && !archive.has_duplicate_names())?;
    archive.validate_header_consistency()?;
    let mut parts = Parts::new();
    let mut remaining = MAX_BYTES;
    let mut budget = MAX_NODES;
    let pattern = if ext == "docx" { &WORD } else { &BOOK };
    for i in 0..archive.len() {
        let part = archive.by_index(i)?;
        let size = part.size();
        require(size <= remaining as u64 && !part.is_symlink())?;
        if part.is_dir() {
            require(size == 0)?;
            continue;
        }
        let path = std::str::from_utf8(part.name_raw())?.to_owned();
        require(!parts.contains_key(&path) && (COMMON.is_match(&path) || pattern.is_match(&path)))?;
        let mut bytes = Vec::new();
        part.take(size + 1).read_to_end(&mut bytes)?;
        require(bytes.len() as u64 == size)?;
        remaining -= bytes.len();
        let xml = decoded(bytes)?;
        let mut node = Node::parse(&xml, &mut budget)?;
        if path.starts_with("docProps/") {
            node.clear();
        }
        if path.ends_with(".rels") {
            for rel in &node.children {
                let target = rel.attr("Target").ok_or("relationship")?;
                require(
                    rel.attr("TargetMode").is_none_or(|m| m == "Internal")
                        && !target.contains([':', '\\'])
                        && !target.starts_with("//")
                        && !target.split('/').any(|s| s == ".."),
                )?;
            }
        }
        parts.insert(path, node);
    }
    require(parts.contains_key("[Content_Types].xml"))?;
    if ext == "docx" {
        word::validate(&parts)?;
    } else {
        excel::validate(&parts)?;
    }
    Ok(parts)
}

/// A part may be written in UTF-16, which its first bytes tell.
fn decoded(bytes: Vec<u8>) -> Result<String> {
    Ok(match encoding_rs::Encoding::for_bom(&bytes) {
        Some((encoding, mark)) if encoding != encoding_rs::UTF_8 => encoding
            .decode_without_bom_handling_and_without_replacement(&bytes[mark..])
            .ok_or("encoding")?
            .into_owned(),
        _ => String::from_utf8(bytes)?,
    })
}

fn pack(parts: &Parts) -> Result<Vec<u8>> {
    let mut archive = ZipWriter::new(Cursor::new(Vec::new()));
    let mut remaining = MAX_BYTES;
    for (path, node) in parts {
        let mut xml = String::from(r#"<?xml version="1.0" encoding="UTF-8"?>"#);
        node.serialize(&mut xml)?;
        remaining = remaining.checked_sub(xml.len()).ok_or("size")?;
        archive.start_file(
            path,
            SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated),
        )?;
        archive.write_all(xml.as_bytes())?;
    }
    let result = archive.finish()?.into_inner();
    require(result.len() <= MAX_BYTES)?;
    Ok(result)
}

fn verify(parts: Parts, ext: &str, sought: Option<&Sought>) -> Result<Vec<u8>> {
    let result = pack(&parts)?;
    let names: Vec<_> = parts.into_keys().collect();
    let mut saved = load(&result, ext)?;
    require(saved.keys().eq(names.iter()))?;
    if let Some(sought) = sought {
        require(sought.counts.values().all(|n| *n > 0))?;
        let mut check = sought.again();
        process(&mut saved, ext, &mut check, false)?;
        require(check.counts.values().all(|n| *n == 0) && !conceal(&mut saved, ext, &check)?)?;
    }
    Ok(result)
}

pub(super) fn create(ext: &str, c: &Create) -> Result<Vec<u8>> {
    let mut parts = Parts::new();
    let mut budget = MAX_NODES;
    let mut insert = |name: &str, xml: &str| -> Result<()> {
        parts.insert(name.to_owned(), Node::parse(xml, &mut budget)?);
        Ok(())
    };
    let rels = |kind: &str, target: &str| {
        format!(
            r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{REL}/{kind}" Target="{target}"/></Relationships>"#
        )
    };
    let mut meta = String::from(
        r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>"#,
    );
    let mut mime = |name: &str, kind: &str| {
        write!(
            meta,
            r#"<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.{kind}+xml"/>"#
        )
    };
    let main = if ext == "docx" {
        let name = "word/document.xml";
        insert(name, &word::create(c)?)?;
        mime(name, "wordprocessingml.document.main")?;
        name
    } else {
        let name = "xl/workbook.xml";
        insert(
            name,
            &format!(
                r#"<workbook xmlns="{X}" xmlns:r="{REL}"><sheets><sheet r:id="rId1" name="Sheet1" sheetId="1"/></sheets></workbook>"#
            ),
        )?;
        insert("xl/worksheets/sheet1.xml", &excel::create(c)?)?;
        insert(
            "xl/_rels/workbook.xml.rels",
            &rels("worksheet", "worksheets/sheet1.xml"),
        )?;
        mime(name, "spreadsheetml.sheet.main")?;
        mime("xl/worksheets/sheet1.xml", "spreadsheetml.worksheet")?;
        name
    };
    meta.push_str("</Types>");
    insert("[Content_Types].xml", &meta)?;
    insert("_rels/.rels", &rels("officeDocument", main))?;
    verify(parts, ext, None)
}

pub(super) fn edit(data: &[u8], ext: &str, changes: &[Change]) -> Result<Vec<u8>> {
    let mut parts = load(data, ext)?;
    if ext == "docx" {
        word::edit(&mut parts, changes)?;
    } else {
        excel::edit(&mut parts, changes)?;
    }
    verify(parts, ext, None)
}

/// Take the fields out of what a reader sees. `labels` also reads the tables, which can only be done
/// before anything is taken out of them.
fn process(parts: &mut Parts, ext: &str, sought: &mut Sought, labels: bool) -> Result<usize> {
    if ext == "docx" {
        word::redact(parts, sought, labels)
    } else {
        excel::redact(parts, sought, labels)
    }
}

pub(super) fn redact(
    data: &[u8],
    ext: &str,
    counts: &mut Counts,
) -> Result<(Vec<u8>, usize, &'static str)> {
    let mut parts = load(data, ext)?;
    let mut sought = Sought::new(std::mem::take(counts));
    let units = process(&mut parts, ext, &mut sought, true)?;
    process(&mut parts, ext, &mut sought, false)?; // what a label told, where nothing names it
    conceal(&mut parts, ext, &sought)?;
    let out = verify(parts, ext, Some(&sought))?;
    *counts = sought.counts;
    let kind = if ext == "docx" {
        const { TEXTS.at("document").at("word").words() }
    } else {
        const { TEXTS.at("document").at("excel").words() }
    };
    Ok((out, units, kind))
}

/// What is taken out of the places a reader does not see at once.
trait Hidden {
    /// Where it is in `text`; `written` tells that people write there.
    fn hidden(&self, text: &str, written: bool) -> Vec<Range<usize>>;
    /// Whether a formula may go on with it outside of quotes.
    fn part_of_formula(&self) -> bool;
}

impl Hidden for Sought {
    fn hidden(&self, text: &str, written: bool) -> Vec<Range<usize>> {
        self.unseen(text, written)
    }
    fn part_of_formula(&self) -> bool {
        false
    }
}

/// A phrase, only where people write.
struct Phrase<'a>(&'a str);

impl Hidden for Phrase<'_> {
    fn hidden(&self, text: &str, written: bool) -> Vec<Range<usize>> {
        let found = text.match_indices(self.0).filter(|_| written);
        found.map(|(i, one)| i..i + one.len()).collect()
    }
    fn part_of_formula(&self) -> bool {
        true // `SUM` is no phrase there
    }
}

/// Mask it in every attribute and in the text that belongs to no paragraph or cell. A sheet's name
/// cannot hold the mask, and formulas go by it, so such a file is refused.
fn conceal(parts: &mut Parts, ext: &str, what: &dyn Hidden) -> Result<bool> {
    let mut any = false;
    for (path, root) in parts {
        if path.ends_with(".rels") || path == "[Content_Types].xml" {
            root.each(&mut |node| {
                let mut values = node.values().map(|(_, value)| value.as_str());
                require(values.all(|value| what.hidden(value, false).is_empty()))
            })?;
            continue;
        }
        let story = ext == "docx" && word::story(path);
        root.each(&mut |node| {
            require(
                node.namespaces()
                    .all(|name| what.hidden(name, false).is_empty()),
            )?;
            let written = RULES["written"][ext][node.name()].as_array();
            let sheet = node.is(xml::Ns::Excel, "sheet");
            for (key, value) in node.values() {
                let key = key.rsplit(':').next().unwrap_or(key);
                let written = written.is_some_and(|names| names.iter().any(|n| n == key));
                let spans = what.hidden(value, written);
                if !spans.is_empty() {
                    require(!sheet)?;
                    *value = masked(value, &spans);
                    any = true;
                }
            }
            let shown = story && node.is(xml::Ns::Word, "t") || node.is(xml::Ns::Excel, "v");
            if !shown && !node.text.is_empty() {
                let mut spans = what.hidden(&node.text, true);
                if matches!(
                    node.name(),
                    "f" | "formula" | "formula1" | "formula2" | "definedName"
                ) {
                    let all = spans.len();
                    spans.retain(|span| node.text[..span.start].matches('"').count() % 2 == 1);
                    require(spans.len() == all || what.part_of_formula())?;
                }
                if !spans.is_empty() {
                    node.text = masked(&node.text, &spans);
                    any = true;
                }
            }
            Ok(())
        })?;
    }
    Ok(any)
}

fn masked(text: &str, spans: &[Range<usize>]) -> String {
    let mut out = String::new();
    let mut from = 0;
    for span in spans {
        out.push_str(&text[from..span.start]);
        out.push_str(MARKER);
        from = span.end;
    }
    out + &text[from..]
}

/// A run's text, or what stands between two of them: a tab, a line break or a hyphen has an element
/// of its own.
struct Piece<'a> {
    node: &'a mut Node,
    stands: Option<&'static str>,
}

impl Piece<'_> {
    fn text(&self) -> &str {
        self.stands.unwrap_or(&self.node.text)
    }
}

fn runs(nodes: Vec<&mut Node>) -> Vec<Piece<'_>> {
    nodes
        .into_iter()
        .map(|node| Piece { node, stands: None })
        .collect()
}

// Split the edit over the original text runs. Insert the replacement only
// into the first intersecting run, preserving styles on both sides.
fn rewrite(pieces: Vec<Piece<'_>>, spans: &[Range<usize>], value: &str) {
    let mut offset = 0;
    let mut at = 0;
    let mut due = false; // the span began in a piece that has no text of its own
    for Piece { node, stands } in pieces {
        let text = stands.unwrap_or(&node.text);
        let end = offset + text.len();
        let mut next = String::new();
        let mut cursor = 0;
        while let Some(range) = spans.get(at) {
            if range.start >= end {
                break;
            }
            if range.start >= offset {
                next.push_str(&text[cursor..range.start - offset]);
                due = true;
            }
            if due && stands.is_none() {
                next.push_str(value);
                due = false;
            }
            cursor = (range.end - offset).min(text.len());
            if range.end > end {
                break;
            }
            at += 1;
        }
        if cursor != 0 && stands.is_none() {
            next.push_str(&text[cursor..]);
            node.set_text(next);
        }
        offset = end;
    }
}

fn mask(pieces: Vec<Piece<'_>>, sought: &mut Sought, label: Option<Field>) -> Result<bool> {
    let text = pieces.iter().map(Piece::text).collect::<String>();
    require(text.chars().count() <= MAX_SPAN)?;
    let spans = sought.spans(&text, label);
    let whole = spans.len() == 1
        && text[..spans[0].start].trim().is_empty()
        && text[spans[0].end..].trim().is_empty();
    rewrite(pieces, &spans, if whole { "" } else { MARKER });
    Ok(!spans.is_empty())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_file_that_still_holds_a_value_is_not_given_out() {
        for ext in ["docx", "xlsx"] {
            let form: Create = serde_json::from_value(serde_json::json!({
                "title": "Visit",
                "output": format!("a.{ext}"),
                "fields": [{"name": "Mail", "value": "mira@example.org"}],
            }))
            .unwrap();
            let made = create(ext, &form).unwrap();
            let asked = Counts::from([(Field::Email, 0)]);
            let mut sought = Sought::new(asked);
            let mut parts = load(&made, ext).unwrap();
            process(&mut parts, ext, &mut sought, true).unwrap();
            assert!(verify(parts, ext, Some(&sought)).is_ok());
            // The same count, and the file as it was before.
            let missed = load(&made, ext).unwrap();
            assert!(verify(missed, ext, Some(&sought)).is_err());
        }
    }
}
