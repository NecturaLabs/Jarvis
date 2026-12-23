use super::{
    Action, Change, Create, Field, MAX_BYTES, MAX_SPAN, Node, Parts, Phrase, Result, Sought, X,
    conceal, escape, mask, require, runs, xml::Ns::Excel,
};
use crate::matches::{self, Told};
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

static CODES: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"&(?:[A-Za-z]|[0-9]{1,3}|"[^"]*")"#).unwrap());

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

/// The cells that are merged into one, by the first of them: its rows and columns.
fn merges(sheet: &Node) -> Result<HashMap<(u32, u32), (u32, u32)>> {
    let mut found = HashMap::new();
    for merge in sheet.all(Excel, "mergeCell") {
        let (from, to) = merge
            .attr("ref")
            .and_then(|r| r.split_once(':'))
            .ok_or("merge")?;
        let ((left, top), (right, bottom)) = (address(from)?, address(to)?);
        found.insert((top, number(left)), (bottom, number(right) + 1));
    }
    Ok(found)
}

fn number(column: &str) -> u32 {
    column
        .bytes()
        .fold(0, |n, b| n * 26 + u32::from(b - b'A') + 1)
}

/// How many more rows the merged labels of a sheet may stand beside.
const MAX_MERGED: usize = 100_000;

/// What the labels of a sheet tell of its cells, in the order they come.
fn labels(sheet: &Node, strings: &[String]) -> Result<Vec<Option<Told>>> {
    let merges = merges(sheet)?;
    let mut cells = vec![];
    let mut merged = vec![];
    for cell in sheet.all(Excel, "c") {
        let (column, row) = cell_address(cell)?;
        let column = number(column);
        let text = if formula(cell).is_some() {
            "=".into()
        } else {
            value(cell, strings)?
        };
        let (bottom, end) = merges
            .get(&(row, column))
            .copied()
            .unwrap_or((row, column + 1));
        if bottom > row && matches::label(&text).is_some() {
            // It stands beside each of its rows.
            require(merged.len() <= MAX_MERGED)?;
            merged.extend((row + 1..=bottom.min(row + 1000)).map(|row| matches::Cell {
                row,
                columns: column..end,
                text: text.clone(),
            }));
        }
        cells.push(matches::Cell {
            row,
            columns: column..end,
            text,
        });
    }
    let own = cells.len();
    cells.append(&mut merged);
    let mut told = matches::told(&cells, true)?;
    told.truncate(own);
    Ok(told)
}

fn redact_sheet(
    sheet: &mut Node,
    strings: &[String],
    sought: &mut Sought,
    labeled: bool,
) -> Result<()> {
    let mut told = if labeled {
        labels(sheet, strings)?
    } else {
        vec![]
    }
    .into_iter();
    for cell in sheet.many(Excel, "c") {
        let numeric = matches!(cell.attr("t"), None | Some("n" | "b" | "e"));
        let mut v = value(cell, strings)?;
        // A long number may be written with an exponent or a point.
        if numeric
            && v.contains(['E', 'e', '.'])
            && let Ok(n) = v.parse::<f64>()
            && n.fract() == 0.
            && n.abs() < 1e15
        {
            v = format!("{n:.0}");
        }
        let told = told.next().flatten().filter(|t| {
            let (Told::Beside(field) | Told::Below(field)) = t;
            sought.counts.contains_key(field)
        });
        if let Some(f) = formula(cell) {
            require(
                !matches!(told, Some(Told::Below(_))) && sought.unseen(&f.text, true).is_empty(),
            )?;
            let stored = cell.attr("t") == Some("str") || sought.is_day(&v);
            if stored || !sought.unseen(&v, true).is_empty() {
                cell.children.retain(|c| !c.is(Excel, "v"));
            }
            continue;
        }
        if v.is_empty() {
            continue;
        }
        let label = match told {
            Some(Told::Below(field)) => {
                sought.cleared(field, &v);
                clear(cell);
                continue;
            }
            Some(Told::Beside(field)) if numeric || field.beside_label(&v).0 => {
                sought.cleared(field, &v);
                clear(cell);
                continue;
            }
            None if numeric && sought.is_day(&v) => {
                sought.cleared(Field::DateOfBirth, &v);
                clear(cell);
                continue;
            }
            Some(Told::Beside(field)) => Some(field),
            None => None,
        };
        // The digits behind a point are no phone number.
        if numeric && !v.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let mut copy = cell.child("t");
        copy.text = v;
        if mask(runs(vec![&mut copy]), sought, label)? {
            inline(cell, &copy.text);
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
            // The codes for its place and font are no part of the words after them.
            let mut text = String::new();
            let mut from = 0;
            let ends = CODES.find_iter(&node.text).map(|m| (m.start(), m.end()));
            for (start, end) in ends.chain([(node.text.len(), node.text.len())]) {
                let mut words = node.child("t");
                words.text = node.text[from..start].to_owned();
                mask(runs(vec![&mut words]), sought, None)?;
                text.push_str(&words.text);
                text.push_str(&node.text[start..end]);
                from = end;
            }
            node.text = text;
        }
    }
    Ok(())
}

pub(super) fn redact(parts: &mut Parts, sought: &mut Sought, labels: bool) -> Result<usize> {
    let strings = shared(parts)?;
    let mut units = 0;
    for (path, root) in &mut *parts {
        if path.starts_with(SHEETS) {
            redact_sheet(root, &strings, sought, labels)?;
            units += 1;
        } else if path.starts_with("xl/comments") {
            for c in root.many(Excel, "comment") {
                mask(runs(c.many(Excel, "t")), sought, None)?;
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

/// Take what a cell said out of filters, lists of choices and the like, unless another cell says it.
fn hide(parts: &mut Parts, strings: &[String], old: &str) -> Result<()> {
    if old.chars().count() < 3 || NUMERIC.is_match(old) {
        return Ok(());
    }
    for (_, sheet) in parts.iter().filter(|(p, _)| p.starts_with(SHEETS)) {
        for cell in sheet.all(Excel, "c") {
            if value(cell, strings)?.contains(old) {
                return Ok(());
            }
        }
    }
    prune(parts)?;
    conceal(parts, "xlsx", &Phrase(old)).map(drop)
}

pub(super) fn edit(parts: &mut Parts, changes: &[Change]) -> Result<()> {
    for change in changes {
        let (sheet, addr) = change.target.rsplit_once('!').ok_or("address")?;
        let path = select(parts, sheet)?;
        let strings = shared(parts)?;
        let sheet = parts.get_mut(&path).ok_or("sheet")?;
        let cell = sheet
            .all(Excel, "c")
            .into_iter()
            .find(|n| n.attr("r") == Some(addr));
        let old = cell
            .map(|cell| value(cell, &strings))
            .transpose()?
            .unwrap_or_default();
        apply(sheet, addr, change)?;
        if change.action == Action::Redact {
            hide(parts, &strings, &old)?;
        }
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
