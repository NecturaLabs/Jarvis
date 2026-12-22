//! Parse only the supported XML parts. No Office process, templates, macros,
//! external resources, or formula evaluation.
mod excel;
mod word;
mod xml;

use crate::{
    Action, Change, Create, MARKER, MAX_BYTES, Result,
    matches::{self, Counts, Field},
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
use xml::{Node, Ns, REL, W, X, escape};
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
        let mut xml = String::new();
        part.take(size + 1).read_to_string(&mut xml)?;
        require(xml.len() as u64 == size)?;
        remaining -= xml.len();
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

fn verify(parts: Parts, ext: &str, counts: Option<&Counts>) -> Result<Vec<u8>> {
    let result = pack(&parts)?;
    let names: Vec<_> = parts.into_keys().collect();
    let mut saved = load(&result, ext)?;
    require(saved.keys().eq(names.iter()))?;
    if let Some(counts) = counts {
        require(counts.values().all(|n| *n > 0))?;
        let mut check = counts.keys().map(|f| (*f, 0)).collect::<Counts>();
        process(&mut saved, ext, &mut check)?;
        require(check.values().all(|n| *n == 0))?;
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

fn process(parts: &mut Parts, ext: &str, counts: &mut Counts) -> Result<usize> {
    if ext == "docx" {
        word::redact(parts, counts)
    } else {
        excel::redact(parts, counts)
    }
}

pub(super) fn redact(
    data: &[u8],
    ext: &str,
    counts: &mut Counts,
) -> Result<(Vec<u8>, usize, &'static str)> {
    let mut parts = load(data, ext)?;
    let units = process(&mut parts, ext, counts)?;
    let out = verify(parts, ext, Some(counts))?;
    let kind = if ext == "docx" {
        const { TEXTS.at("document").at("word").words() }
    } else {
        const { TEXTS.at("document").at("excel").words() }
    };
    Ok((out, units, kind))
}

// Split the edit over the original text runs. Insert the replacement only
// into the first intersecting run, preserving styles on both sides.
fn rewrite(nodes: Vec<&mut Node>, spans: &[Range<usize>], value: &str) {
    let mut offset = 0;
    let mut at = 0;
    for node in nodes {
        let end = offset + node.text.len();
        let mut next = String::new();
        let mut cursor = 0;
        while let Some(range) = spans.get(at) {
            if range.start >= end {
                break;
            }
            if range.start >= offset {
                next.push_str(&node.text[cursor..range.start - offset]);
                next.push_str(value);
            }
            cursor = (range.end - offset).min(node.text.len());
            if range.end > end {
                break;
            }
            at += 1;
        }
        if cursor != 0 {
            next.push_str(&node.text[cursor..]);
            node.set_text(next);
        }
        offset = end;
    }
}

fn mask(nodes: Vec<&mut Node>, counts: &mut Counts, header: Option<Field>) -> Result<bool> {
    let text = nodes.iter().map(|n| n.text.as_str()).collect::<String>();
    require(text.chars().count() <= MAX_SPAN)?;
    let spans = matches::spans(&text, counts, header);
    let whole = spans.len() == 1
        && text[..spans[0].start].trim().is_empty()
        && text[spans[0].end..].trim().is_empty();
    rewrite(nodes, &spans, if whole { "" } else { MARKER });
    Ok(!spans.is_empty())
}
