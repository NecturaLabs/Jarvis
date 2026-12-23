use super::{
    Action, Change, Create, Field, MAX_SPAN, Node, Parts, Phrase, Piece, Result, Sought, W,
    conceal, escape, mask, require, rewrite, xml::Ns::Word,
};
use crate::matches::{self, Told};
use std::{collections::HashMap, fmt::Write};

pub(super) fn create(c: &Create) -> Result<String> {
    let mut xml = format!(
        r#"<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:rPr><w:b/><w:sz w:val="32"/></w:rPr><w:t xml:space="preserve">{}</w:t></w:r></w:p><w:tbl><w:tblGrid><w:gridCol w:w="3400"/><w:gridCol w:w="5600"/></w:tblGrid>"#,
        escape(&c.title)
    );
    for entry in &c.fields {
        xml.push_str("<w:tr>");
        for value in [entry.name.as_str(), entry.value.as_deref().unwrap_or("")] {
            write!(
                xml,
                r#"<w:tc><w:p><w:r><w:t xml:space="preserve">{}</w:t></w:r></w:p></w:tc>"#,
                escape(value)
            )?;
        }
        xml.push_str("</w:tr>");
    }
    xml.push_str("</w:tbl></w:body></w:document>");
    Ok(xml)
}

pub(super) fn story(path: &str) -> bool {
    matches!(
        path,
        "word/document.xml" | "word/footnotes.xml" | "word/endnotes.xml" | "word/comments.xml"
    ) || path.starts_with("word/header")
        || path.starts_with("word/footer")
}

fn check(node: &Node, paragraph: bool) -> Result<()> {
    if node.ns == Word {
        require(!matches!(
            node.name(),
            "ins"
                | "del"
                | "delText"
                | "instrText"
                | "fldSimple"
                | "fldChar"
                | "object"
                | "drawing"
                | "altChunk"
                | "moveFrom"
                | "moveTo"
                | "pict"
        ))?;
        match node.name() {
            "p" => require(!paragraph)?,
            "t" => require(paragraph && node.children.is_empty())?,
            _ => {}
        }
    }
    for child in &node.children {
        check(child, paragraph || node.is(Word, "p"))?;
    }
    Ok(())
}

pub(super) fn validate(parts: &Parts) -> Result<()> {
    require(
        parts
            .get("word/document.xml")
            .is_some_and(|root| root.is(Word, "document")),
    )?;
    for (path, root) in parts {
        if story(path) {
            check(root, false)?;
            for p in root.all(Word, "p") {
                require(text(p).chars().count() <= MAX_SPAN)?;
            }
        }
    }
    Ok(())
}

/// What an element between two texts of a run stands for. Elsewhere `w:tab` sets where tabs stop.
fn stands(node: &Node) -> Option<&'static str> {
    if node.ns != Word {
        return None;
    }
    match node.name() {
        "tab" | "ptab" => Some("\t"),
        "br" | "cr" => Some("\n"),
        "noBreakHyphen" => Some("-"),
        _ => None,
    }
}

fn text(node: &Node) -> String {
    fn read(node: &Node, run: bool, out: &mut String) {
        if node.is(Word, "t") {
            out.push_str(&node.text);
        } else if let Some(stands) = stands(node).filter(|_| run) {
            out.push_str(stands);
        } else {
            let run = node.is(Word, "r");
            node.children.iter().for_each(|child| read(child, run, out));
        }
    }
    let mut out = String::new();
    read(node, false, &mut out);
    out
}

fn pieces(node: &mut Node) -> Vec<Piece<'_>> {
    fn read<'a>(node: &'a mut Node, run: bool, out: &mut Vec<Piece<'a>>) {
        let stands = stands(node).filter(|_| run);
        if stands.is_some() || node.is(Word, "t") {
            out.push(Piece { node, stands });
        } else {
            let run = node.is(Word, "r");
            node.children
                .iter_mut()
                .for_each(|child| read(child, run, out));
        }
    }
    let mut out = vec![];
    read(node, false, &mut out);
    out
}

/// Whether it is a digit or an `@` by the number of its sign in a font, which no search reads. The fonts
/// of pictures have others in these places.
fn drawn_digit(node: &Node) -> bool {
    node.is(Word, "sym")
        && node.local_attr("char").is_some_and(|code| {
            u32::from_str_radix(code, 16).is_ok_and(|n| matches!(n & 0xff, 0x30..=0x39 | 0x40))
        })
        && !node.local_attr("font").is_some_and(|font| {
            let font = font.to_lowercase();
            font.contains("dings") || font.contains("bats")
        })
}

/// The cells of a row, also those inside a content control.
fn within<'a>(node: &'a Node, name: &str, out: &mut Vec<&'a Node>) {
    for child in &node.children {
        if child.is(Word, name) {
            out.push(child);
        } else if !child.is(Word, "tbl") && !child.is(Word, "p") {
            within(child, name, out);
        }
    }
}

/// The label of each cell of a table, in the order its cells come.
fn labels(table: &Node) -> Result<Vec<Option<Field>>> {
    let mut cells = vec![];
    let mut above: HashMap<u32, String> = HashMap::new();
    let mut rows = vec![];
    within(table, "tr", &mut rows);
    for (row, line) in rows.iter().enumerate() {
        let mut column = 0;
        let mut found = vec![];
        within(line, "tc", &mut found);
        for cell in found {
            let set = |name| {
                let of = cell.children.iter().find(|n| n.is(Word, "tcPr"))?;
                of.children.iter().find(|n| n.is(Word, name))
            };
            let wide = set("gridSpan").and_then(|n| n.local_attr("val")?.parse().ok());
            let end = column + wide.unwrap_or(1).clamp(1, 1024);
            // A cell that goes on from the row above says what that one says.
            let goes_on = set("vMerge").is_some_and(|n| n.local_attr("val") != Some("restart"));
            let text = if goes_on {
                above.get(&column).cloned().unwrap_or_default()
            } else {
                text(cell)
            };
            above.insert(column, text.clone());
            cells.push(matches::Cell {
                row: row as u32,
                columns: column..end,
                text,
            });
            column = end;
        }
    }
    let told = matches::told(&cells, false)?;
    Ok(told
        .into_iter()
        .map(|t| t.map(|(Told::Beside(f) | Told::Below(f))| f))
        .collect())
}

fn walk(
    node: &mut Node,
    sought: &mut Sought,
    label: Option<Field>,
    cells: &mut Option<std::vec::IntoIter<Option<Field>>>,
) -> Result<()> {
    // Whoever made a change or a comment is told by name.
    if node.ns == Word && node.local_attr("author").is_some() {
        node.remove_local("author");
        node.remove_local("initials");
        let mut prefix = "w".to_string();
        if let Some((name, _)) = node.qualified_name().split_once(':') {
            prefix = name.into();
        } else {
            node.set("xmlns:w", W);
        }
        node.set(&format!("{prefix}:author"), "Reviewer");
    }
    if !sought.counts.is_empty() {
        // The date behind a date picker, written otherwise than the one it shows.
        if node.is(Word, "date") && sought.counts.contains_key(&Field::DateOfBirth) {
            node.remove_local("fullDate");
        }
        require(!drawn_digit(node))?;
    }
    if node.is(Word, "p") {
        mask(pieces(node), sought, label)?;
        return node
            .children
            .iter_mut()
            .try_for_each(|n| walk(n, sought, None, &mut None));
    }
    let mut own;
    let cells = if node.is(Word, "tbl") && cells.is_some() {
        own = Some(labels(node)?.into_iter());
        &mut own
    } else {
        cells
    };
    let mut before = None; // a paragraph that is only a label tells of the next one
    for child in &mut node.children {
        if child.is(Word, "tc") {
            let label = cells.as_mut().and_then(Iterator::next).flatten();
            walk(child, sought, label, cells)?;
        } else if child.is(Word, "p") {
            let said = text(child);
            walk(child, sought, label.or(before), cells)?;
            if !said.trim().is_empty() {
                before = cells.as_ref().and_then(|_| matches::label(&said));
            }
        } else {
            walk(child, sought, label, cells)?;
        }
    }
    Ok(())
}

pub(super) fn redact(parts: &mut Parts, sought: &mut Sought, labels: bool) -> Result<usize> {
    let mut units = 0;
    for (path, root) in parts {
        if story(path) {
            units += 1;
            walk(root, sought, None, &mut labels.then(|| vec![].into_iter()))?;
        }
    }
    Ok(units)
}

fn write_cell(cell: &mut Node, value: &str) -> Result<()> {
    require(cell.all(Word, "tbl").is_empty())?;
    let mut runs = cell.many(Word, "t").into_iter();
    if let Some(first) = runs.next() {
        first.set_text(value.to_owned());
        for other in runs {
            other.text.clear();
        }
    } else {
        let p = cell
            .children
            .iter_mut()
            .find(|n| n.is(Word, "p"))
            .ok_or("paragraph")?;
        p.add("r").add("t").set_text(value.to_owned());
    }
    Ok(())
}

fn field(root: &mut Node, change: &Change, copy_budget: &mut usize) -> Result<()> {
    let mut tables = root.many(Word, "tbl");
    let mut found = None;
    let mut last = None;
    let mut multiple = false;
    for (t, table) in tables.iter().enumerate() {
        for (i, row) in table
            .children
            .iter()
            .enumerate()
            .filter(|(_, n)| n.is(Word, "tr"))
        {
            let cells = row
                .children
                .iter()
                .filter(|n| n.is(Word, "tc"))
                .collect::<Vec<_>>();
            if cells.len() != 2 {
                continue;
            }
            if text(cells[0]).trim() == change.target {
                require(found.is_none())?;
                found = Some((t, i));
            }
            if let Some((prev, _)) = last {
                multiple |= prev != t;
            }
            last = Some((t, i));
        }
    }
    let (t, i) = if change.action == Action::Add {
        require(found.is_none() && !multiple)?;
        let (t, i) = last.ok_or("table")?;
        let table = &mut tables[t];
        // Bound the total memory consumed by cloning a large template row
        // throughout a batch, before the final XML size check.
        *copy_budget = copy_budget
            .checked_sub(table.children[i].copy_size())
            .ok_or("template size")?;
        let mut row = table.children[i].clone();
        for tag in ["sdt", "bookmarkStart", "hyperlink"] {
            require(row.all(Word, tag).is_empty())?;
        }
        let label = row
            .children
            .iter_mut()
            .find(|n| n.is(Word, "tc"))
            .ok_or("label")?;
        write_cell(label, &change.target)?;
        table.children.insert(i + 1, row);
        (t, i + 1)
    } else {
        found.ok_or("unique form row")?
    };
    if change.action == Action::Remove {
        tables[t].children.remove(i);
    } else {
        let value = tables[t].children[i]
            .children
            .iter_mut()
            .filter(|n| n.is(Word, "tc"))
            .nth(1)
            .ok_or("value")?;
        write_cell(value, change.value())?;
    }
    Ok(())
}

pub(super) fn edit(parts: &mut Parts, changes: &[Change]) -> Result<()> {
    redact(parts, &mut Sought::default(), false)?;
    let mut copy_budget = crate::MAX_BYTES;
    for change in changes {
        if matches!(change.action, Action::Replace | Action::Redact) {
            let mut found = false;
            for root in parts.values_mut() {
                for p in root.many(Word, "p") {
                    let old = text(p);
                    if let Some(start) = old.find(&change.target) {
                        require(!found && old.rfind(&change.target) == Some(start))?;
                        let range = start..start + change.target.len();
                        rewrite(pieces(p), std::slice::from_ref(&range), change.value());
                        found = true;
                    }
                }
            }
            require(found)?;
            if change.action == Action::Redact {
                // It may stand there once more, written with other spaces or marks without width.
                for p in parts.values().flat_map(|root| root.all(Word, "p")) {
                    require(matches::phrase(&text(p), &change.target).is_empty())?;
                }
                conceal(parts, "docx", &Phrase(&change.target))?;
            }
        } else {
            field(
                parts.get_mut("word/document.xml").ok_or("document")?,
                change,
                &mut copy_budget,
            )?;
        }
    }
    Ok(())
}
