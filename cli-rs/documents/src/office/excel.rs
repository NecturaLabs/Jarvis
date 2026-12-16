use super::{
    Action, Change, Counts, Create, MAX_BYTES, MAX_SPAN, Node, Ns::Excel, Parts, Result, X, escape,
    mask, matches, require,
};
use regex::Regex;
use std::{
    collections::{HashMap, HashSet},
    fmt::Write,
    sync::LazyLock,
};

const BOOK: &str = "xl/workbook.xml";
const SHARED: &str = "xl/sharedStrings.xml";
const SHEETS: &str = "xl/worksheets/";
static NUMERIC: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^-?(?:0|[1-9][0-9]{0,13})(?:\.[0-9]+)?$").unwrap());

pub(super) fn create(c: &Create) -> Result<String> {
    let mut xml = format!(
        r#"<worksheet xmlns="{X}"><cols><col min="1" max="2" width="38" customWidth="1"/></cols><sheetData>"#
    );
    let rows = std::iter::once((&c.title, None))
        .chain(c.fields.iter().map(|f| (&f.name, f.value.as_ref())));
    for (i, (name, value)) in rows.enumerate() {
        let row = i + 1;
        write!(xml, r#"<row r="{row}">"#)?;
        for (col, s) in [("A", Some(name)), ("B", value)] {
            if let Some(v) = s {
                write!(
                    xml,
                    r#"<c r="{col}{row}" t="inlineStr"><is><t xml:space="preserve">{}</t></is></c>"#,
                    escape(v)
                )?;
            }
        }
        xml.push_str("</row>");
    }
    xml.push_str("</sheetData></worksheet>");
    Ok(xml)
}

fn address(addr: &str) -> Result<(&str, u32)> {
    let col = addr.trim_end_matches(|c: char| c.is_ascii_digit());
    let rest = &addr[col.len()..];
    require(
        (1..=3).contains(&col.len())
            && col.bytes().all(|b| b.is_ascii_uppercase())
            && (col.len(), col) <= (3, "XFD")
            && !rest.starts_with('0'),
    )?;
    let row = rest.parse::<u32>()?;
    require((1..=1048576).contains(&row))?;
    Ok((col, row))
}

fn cell_address(cell: &Node) -> Result<(&str, u32)> {
    address(cell.attr("r").ok_or("cell address")?)
}

fn shared(parts: &Parts) -> Result<Vec<String>> {
    let mut strings = vec![];
    if let Some(table) = parts.get(SHARED) {
        for si in table.children.iter().filter(|n| n.is(Excel, "si")) {
            let value = text(si);
            require(value.chars().count() <= MAX_SPAN)?;
            strings.push(value);
        }
    }
    Ok(strings)
}

fn text(n: &Node) -> String {
    n.all(Excel, "t").iter().map(|n| n.text.as_str()).collect()
}

fn index(cell: &Node) -> Result<usize> {
    let v = cell
        .children
        .iter()
        .find(|n| n.is(Excel, "v"))
        .ok_or("string")?;
    Ok(v.text.parse()?)
}

fn value(cell: &Node, strings: &[String]) -> Result<String> {
    let v = match cell.attr("t") {
        Some("s") => strings.get(index(cell)?).ok_or("shared string")?.clone(),
        Some("inlineStr") => text(cell),
        _ => cell
            .children
            .iter()
            .find(|n| n.is(Excel, "v"))
            .map_or_else(String::new, |n| n.text.clone()),
    };
    require(v.chars().count() <= MAX_SPAN)?;
    Ok(v)
}

fn formula(cell: &Node) -> Option<&Node> {
    cell.children.iter().find(|n| n.is(Excel, "f"))
}

pub(super) fn validate(parts: &Parts) -> Result<()> {
    let book = parts.get(BOOK).ok_or("workbook")?;
    require(book.is(Excel, "workbook"))?;
    let sheets = book.all(Excel, "sheet");
    let mut names = HashSet::new();
    require(
        !sheets.is_empty()
            && sheets.len() == parts.keys().filter(|p| p.starts_with(SHEETS)).count(),
    )?;
    for s in sheets {
        require(names.insert(s.attr("name").ok_or("sheet name")?.to_lowercase()))?;
    }
    let strings = shared(parts)?;
    let mut remaining = MAX_BYTES;
    for (_, sheet) in parts.iter().filter(|(p, _)| p.starts_with(SHEETS)) {
        require(sheet.is(Excel, "worksheet") && sheet.all(Excel, "sheetData").len() == 1)?;
        let mut seen = HashSet::new();
        let mut rows = HashSet::new();
        for row in sheet.all(Excel, "row") {
            let r = row.attr("r").ok_or("row")?.parse::<u32>()?;
            require(rows.insert(r))?;
            for cell in row.children.iter().filter(|n| n.is(Excel, "c")) {
                let (col, num) = cell_address(cell)?;
                require(num == r && seen.insert((col, num)))?;
                for tag in ["v", "f", "is"] {
                    require(cell.children.iter().filter(|n| n.is(Excel, tag)).count() <= 1)?;
                }
                let inline = cell.attr("t") == Some("inlineStr");
                require(!cell.children.iter().any(|n| {
                    if inline {
                        n.is(Excel, "v")
                    } else {
                        n.is(Excel, "is")
                    }
                }))?;
                if let Some(f) = formula(cell) {
                    require(
                        !f.text.contains(['"', '[']) && !inline && cell.attr("t") != Some("s"),
                    )?;
                }
                remaining = remaining
                    .checked_sub(value(cell, &strings)?.len())
                    .ok_or("string limit")?;
            }
        }
        require(seen.len() == sheet.all(Excel, "c").len())?;
    }
    Ok(())
}

fn prune(parts: &mut Parts) -> Result<()> {
    let mut used = HashSet::new();
    for (_, sheet) in parts.iter().filter(|(p, _)| p.starts_with(SHEETS)) {
        for cell in sheet.all(Excel, "c") {
            if cell.attr("t") == Some("s") {
                used.insert(index(cell)?);
            }
        }
    }
    if let Some(table) = parts.get_mut(SHARED) {
        for (i, item) in table
            .children
            .iter_mut()
            .filter(|n| n.is(Excel, "si"))
            .enumerate()
        {
            if !used.contains(&i) {
                item.clear();
            }
        }
    }
    Ok(())
}

fn clear(cell: &mut Node) {
    cell.children.clear();
    cell.text.clear();
    cell.remove("t");
}
fn inline(cell: &mut Node, value: &str) {
    clear(cell);
    if !value.is_empty() {
        cell.set("t", "inlineStr");
        cell.add("is").add("t").set_text(value.into());
    }
}

// The two-column forms we create put a title in A1 and a label beside
// each value. Treating those labels as column headers erases later labels
// and leaves the actual values in B intact.
fn form_layout(sheet: &Node, strings: &[String]) -> Result<bool> {
    if !sheet.all(Excel, "mergeCells").is_empty() {
        return Ok(false);
    }
    let rows = sheet.all(Excel, "row");
    let Some((title, body)) = rows.split_first() else {
        return Ok(false);
    };
    let cells = title.all(Excel, "c");
    if cells.len() != 1
        || cells[0].attr("r") != Some("A1")
        || cells[0].attr("t") != Some("inlineStr")
        || matches::label(&value(cells[0], strings)?).is_some()
    {
        return Ok(false);
    }
    let mut has_labeled_pair = false;
    for row in body {
        let cells = row.all(Excel, "c");
        if !(1..=2).contains(&cells.len())
            || cell_address(cells[0])?.0 != "A"
            || cells[0].attr("t") != Some("inlineStr")
            || (cells.len() == 2 && cell_address(cells[1])?.0 != "B")
        {
            return Ok(false);
        }
        if cells.len() == 2
            && let Some(label) = matches::label(&value(cells[0], strings)?)
        {
            let adjacent = value(cells[1], strings)?;
            if !adjacent.is_empty()
                && label.find(&adjacent, true).is_empty()
                && !NUMERIC.is_match(&adjacent)
            {
                return Ok(false);
            }
            has_labeled_pair = true;
        }
    }
    Ok(has_labeled_pair)
}

fn redact_sheet(sheet: &mut Node, strings: &[String], counts: &mut Counts) -> Result<()> {
    let form = form_layout(sheet, strings)?;
    let mut row_label = None;
    let mut headers = HashMap::new();
    for cell in sheet.many(Excel, "c") {
        let col = cell_address(cell)?.0.to_owned();
        let v = value(cell, strings)?;
        let header = if form {
            if col == "A" {
                row_label = matches::label(&v);
                None
            } else {
                row_label.take()
            }
        } else {
            headers.get(&col).copied()
        }
        .filter(|k| counts.contains_key(k));
        if let Some(f) = formula(cell) {
            require(header.is_none() && counts.keys().all(|k| k.find(&f.text, false).is_empty()))?;
            if cell.attr("t") == Some("str") || counts.keys().any(|k| !k.find(&v, false).is_empty())
            {
                cell.children.retain(|c| !c.is(Excel, "v"));
            }
        } else if !form && let Some(label) = matches::label(&v) {
            headers.insert(col, label);
        } else if !v.is_empty() {
            if let Some(field) = header {
                clear(cell);
                *counts.get_mut(&field).ok_or("field")? += 1;
            } else {
                let mut copy = cell.child("t");
                copy.text = v;
                if mask(vec![&mut copy], counts, None)? {
                    inline(cell, &copy.text);
                }
            }
        }
    }
    for tag in [
        "oddHeader",
        "oddFooter",
        "evenHeader",
        "evenFooter",
        "firstHeader",
        "firstFooter",
    ] {
        for node in sheet.many(Excel, tag) {
            mask(vec![node], counts, None)?;
        }
    }
    Ok(())
}

pub(super) fn redact(parts: &mut Parts, counts: &mut Counts) -> Result<usize> {
    let strings = shared(parts)?;
    let mut units = 0;
    for (path, root) in &mut *parts {
        if path.starts_with(SHEETS) {
            redact_sheet(root, &strings, counts)?;
            units += 1;
        } else if path.starts_with("xl/comments") {
            for c in root.many(Excel, "comment") {
                mask(c.many(Excel, "t"), counts, None)?;
            }
            for author in root.many(Excel, "author") {
                author.text = "Reviewer".into();
            }
        }
    }
    prune(parts)?;
    Ok(units)
}

fn select(parts: &Parts, name: &str) -> Result<String> {
    let sheets = parts[BOOK].all(Excel, "sheet");
    let sheet = sheets
        .iter()
        .find(|n| n.attr("name") == Some(name))
        .ok_or("sheet")?;
    if let Some(rels) = parts.get("xl/_rels/workbook.xml.rels") {
        let id = sheet.local_attr("id").ok_or("relationship id")?;
        let mut matching = rels.children.iter().filter(|r| r.attr("Id") == Some(id));
        let target = matching
            .next()
            .and_then(|r| r.attr("Target"))
            .ok_or("relationship")?;
        require(matching.next().is_none())?;
        let path = target
            .strip_prefix('/')
            .map_or_else(|| format!("xl/{target}"), str::to_owned);
        require(path.starts_with(SHEETS) && parts.contains_key(&path))?;
        Ok(path)
    } else {
        require(sheets.len() == 1)?;
        Ok(parts
            .keys()
            .find(|p| p.starts_with(SHEETS))
            .ok_or("sheet")?
            .clone())
    }
}

fn apply(sheet: &mut Node, addr: &str, change: &Change) -> Result<()> {
    let (col, num) = address(addr)?;
    let data = sheet
        .children
        .iter_mut()
        .find(|n| n.is(Excel, "sheetData"))
        .ok_or("data")?;
    let row_idx = if let Some(i) = data
        .children
        .iter()
        .position(|n| n.is(Excel, "row") && n.attr("r") == Some(&num.to_string()))
    {
        i
    } else {
        require(change.action == Action::Add)?;
        let mut row = data.child("row");
        row.set("r", &num.to_string());
        let i = data
            .children
            .iter()
            .position(|r| {
                r.attr("r")
                    .and_then(|s| s.parse::<u32>().ok())
                    .is_some_and(|n| n > num)
            })
            .unwrap_or(data.children.len());
        data.children.insert(i, row);
        i
    };
    let row = &mut data.children[row_idx];
    let existing = row
        .children
        .iter()
        .position(|n| n.is(Excel, "c") && n.attr("r") == Some(addr));
    let index = if let Some(index) = existing {
        let cell = &row.children[index];
        require(
            change.action != Action::Add
                || (formula(cell).is_none()
                    && !cell
                        .children
                        .iter()
                        .any(|n| n.is(Excel, "v") || n.is(Excel, "is"))),
        )?;
        index
    } else {
        require(change.action == Action::Add)?;
        let mut new = row.child("c");
        new.set("r", addr);
        let i = row
            .children
            .iter()
            .position(|n| {
                cell_address(n).is_ok_and(|(other, _)| (other.len(), other) > (col.len(), col))
            })
            .unwrap_or(row.children.len());
        row.children.insert(i, new);
        i
    };
    let cell = &mut row.children[index];
    match change.action {
        Action::Remove => {
            row.children.remove(index);
        }
        Action::Clear => clear(cell),
        _ if cell.attr("t").unwrap_or("n") == "n" && NUMERIC.is_match(change.value()) => {
            clear(cell);
            cell.add("v").text = change.value().into();
        }
        _ => inline(cell, change.value()),
    }
    if existing.is_none() {
        sheet.children.retain(|n| !n.is(Excel, "dimension"));
    }
    Ok(())
}

pub(super) fn edit(parts: &mut Parts, changes: &[Change]) -> Result<()> {
    for change in changes {
        let (sheet, addr) = change.target.rsplit_once('!').ok_or("address")?;
        let path = select(parts, sheet)?;
        apply(parts.get_mut(&path).ok_or("sheet")?, addr, change)?;
    }
    prune(parts)?;
    for (name, sheet) in parts {
        if name.starts_with(SHEETS) {
            for cell in sheet.many(Excel, "c") {
                if formula(cell).is_some() {
                    cell.children.retain(|n| !n.is(Excel, "v"));
                }
            }
        } else if name == BOOK {
            for calc in sheet.many(Excel, "calcPr") {
                calc.set("fullCalcOnLoad", "1");
            }
        }
    }
    Ok(())
}
