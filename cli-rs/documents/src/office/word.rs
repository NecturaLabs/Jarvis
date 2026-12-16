use super::{
    Action, Change, Counts, Create, Field, MAX_SPAN, Node, Ns::Word, Parts, Result, W, escape,
    mask, matches, require, rewrite,
};
use std::fmt::Write;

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

fn story(path: &str) -> bool {
    matches!(
        path,
        "word/document.xml" | "word/footnotes.xml" | "word/endnotes.xml" | "word/comments.xml"
    ) || path.starts_with("word/header")
        || path.starts_with("word/footer")
}

fn check(node: &Node, paragraph: bool, table: bool) -> Result<()> {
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
            "tbl" => require(!table)?,
            "t" => require(paragraph && node.children.is_empty())?,
            _ => {}
        }
    }
    for child in &node.children {
        check(
            child,
            paragraph || node.is(Word, "p"),
            table || node.is(Word, "tbl"),
        )?;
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
            check(root, false, false)?;
            for p in root.all(Word, "p") {
                require(text(p).chars().count() <= MAX_SPAN)?;
            }
        }
    }
    Ok(())
}

fn text(node: &Node) -> String {
    node.all(Word, "t")
        .iter()
        .map(|n| n.text.as_str())
        .collect()
}

fn walk(node: &mut Node, counts: &mut Counts, label: Option<Field>) -> Result<()> {
    if node.is(Word, "comment") {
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
    if node.is(Word, "p") {
        mask(node.many(Word, "t"), counts, label)?;
    } else if node.is(Word, "tr") {
        let mut previous = None;
        for c in &mut node.children {
            if c.is(Word, "tc") {
                let next = matches::label(&text(c));
                walk(c, counts, previous)?;
                previous = next;
            } else {
                walk(c, counts, None)?;
            }
        }
    } else {
        for child in &mut node.children {
            walk(child, counts, label)?;
        }
    }
    Ok(())
}

pub(super) fn redact(parts: &mut Parts, counts: &mut Counts) -> Result<usize> {
    let mut units = 0;
    for (path, root) in parts {
        if story(path) {
            units += 1;
            walk(root, counts, None)?;
        }
    }
    Ok(units)
}

fn write_cell(cell: &mut Node, value: &str) -> Result<()> {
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
    redact(parts, &mut Counts::new())?;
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
                        rewrite(
                            p.many(Word, "t"),
                            std::slice::from_ref(&range),
                            change.value(),
                        );
                        found = true;
                    }
                }
            }
            require(found)?;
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
