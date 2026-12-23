//! Plain AcroForm text widgets and exact, unique Tj edits. Serialize a fresh
//! object graph so prior revisions and superseded appearances cannot survive.
use crate::{Action, Change, Create, MARKER, MAX_BYTES, Result, require};
use encoding_rs::WINDOWS_1252;
use lopdf::{
    Dictionary, Document, LoadOptions, Object, ObjectId, Stream, StringFormat,
    content::{Content, Operation},
    decode_text_string, dictionary, text_string,
};

fn font() -> Dictionary {
    dictionary! {"Type"=>"Font","Subtype"=>"Type1","BaseFont"=>"Helvetica","Encoding"=>"WinAnsiEncoding"}
}

fn literal(text: &str) -> Result<Object> {
    let (bytes, _, error) = WINDOWS_1252.encode(text);
    require(!error)?;
    Ok(Object::String(
        bytes.into_owned(),
        StringFormat::Hexadecimal,
    ))
}

fn label(text: &str, x: i32, y: i32, size: i32) -> Result<Vec<Operation>> {
    Ok(vec![
        Operation::new("BT", vec![]),
        Operation::new("Tf", vec!["Helv".into(), size.into()]),
        Operation::new("Td", vec![x.into(), y.into()]),
        Operation::new("Tj", vec![literal(text)?]),
        Operation::new("ET", vec![]),
    ])
}

pub(super) fn create(c: &Create) -> Result<Vec<u8>> {
    let mut doc = Document::with_version("1.7");
    let pages = doc.new_object_id();
    let mut operations = label(&c.title, 54, 720, 18)?;
    let mut changes = vec![];
    for (i, entry) in c.fields.iter().enumerate() {
        let y = 654 - 42 * i as u32;
        operations.extend(label(&entry.name, 54, y as i32 + 7, 11)?);
        changes.push(Change {
            action: Action::Add,
            target: entry.name.clone(),
            value: entry.value.clone(),
            page: Some(1),
            x: Some(230),
            y: Some(y),
            width: Some(316),
        });
    }
    let content = doc.add_object(Stream::new(
        dictionary! {},
        Content { operations }.encode()?,
    ));
    let page = doc.add_object(dictionary! {
        "Type"=>"Page","Parent"=>pages,"Contents"=>content,
        "Resources"=>dictionary!{"Font"=>dictionary!{"Helv"=>font()}},
        "MediaBox"=>vec![0.into(),0.into(),612.into(),792.into()]
    });
    doc.set_object(
        pages,
        dictionary! {"Type"=>"Pages","Kids"=>vec![page.into()],"Count"=>1},
    );
    let catalog = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>pages});
    doc.trailer.set("Root", catalog);
    rewrite(doc, &changes)
}

fn load(data: &[u8]) -> Result<Document> {
    require(data.starts_with(b"%PDF-") && data.len() <= MAX_BYTES)?;
    let doc = Document::load_mem_with_options(
        data,
        LoadOptions {
            strict: true,
            max_decompressed_size: Some(MAX_BYTES),
            ..Default::default()
        },
    )?;
    require(
        !doc.is_encrypted()
            && doc.encryption_state.is_none()
            && doc.max_id <= 1_000_000
            && doc.objects.len() <= 100_000,
    )?;
    let catalog = doc.catalog()?;
    for key in ["OpenAction", "Names", "Perms", "AA"] {
        require(!catalog.has(key.as_bytes()))?;
    }
    if catalog.has(b"AcroForm") {
        let form = catalog.get_deref(b"AcroForm", &doc)?.as_dict()?;
        require(!form.has(b"XFA") && !form.has(b"CO"))?;
    }
    for object in doc.objects.values() {
        if let Object::Dictionary(d) = object {
            require(
                !d.has(b"AA")
                    && !d.has(b"JS")
                    && !d.has(b"OpenAction")
                    && !matches!(
                        d.get(b"S").and_then(Object::as_name),
                        Ok(b"JavaScript" | b"Launch" | b"SubmitForm" | b"ImportData")
                    ),
            )?;
        }
    }
    require(!doc.get_pages().is_empty())?;
    Ok(doc)
}

pub(super) fn edit(data: &[u8], changes: &[Change]) -> Result<Vec<u8>> {
    rewrite(load(data)?, changes)
}

fn refs(doc: &Document, dict: &Dictionary, key: &[u8]) -> Result<Vec<ObjectId>> {
    if !dict.has(key) {
        return Ok(vec![]);
    }
    let arr = dict.get_deref(key, doc)?.as_array()?;
    require(arr.len() <= 4096)?;
    Ok(arr
        .iter()
        .map(|obj| obj.as_reference())
        .collect::<lopdf::Result<Vec<_>>>()?)
}

fn array(ids: &[ObjectId]) -> Vec<Object> {
    ids.iter().copied().map(Object::Reference).collect()
}

fn fields(doc: &Document) -> Result<Vec<ObjectId>> {
    let catalog = doc.catalog()?;
    if !catalog.has(b"AcroForm") {
        return Ok(vec![]);
    }
    let form = catalog.get_deref(b"AcroForm", doc)?.as_dict()?;
    require(form.has(b"Fields"))?;
    refs(doc, form, b"Fields")
}

fn annotations(doc: &Document, page: ObjectId) -> Result<Vec<ObjectId>> {
    refs(doc, doc.get_dictionary(page)?, b"Annots")
}

fn find(doc: &Document, ids: &[ObjectId], name: &str) -> Result<Option<ObjectId>> {
    let mut result = None;
    for &id in ids {
        let field = doc.get_dictionary(id)?;
        if field.has(b"T") && decode_text_string(field.get_deref(b"T", doc)?)? == name {
            require(result.is_none())?;
            result = Some(id);
        }
    }
    Ok(result)
}

fn rectangle(obj: &Object) -> Result<[f64; 4]> {
    let mut rect = [0.; 4];
    let numbers = obj.as_array()?;
    require(numbers.len() == 4)?;
    for (i, n) in numbers.iter().enumerate() {
        rect[i] = n.as_float_f64()?;
    }
    require(rect.iter().all(|x| x.is_finite()) && rect[0] < rect[2] && rect[1] < rect[3])?;
    Ok(rect)
}

fn media_box(doc: &Document, mut id: ObjectId) -> Result<[f64; 4]> {
    for _ in 0..64 {
        let d = doc.get_dictionary(id)?;
        if d.has(b"MediaBox") {
            return rectangle(d.get_deref(b"MediaBox", doc)?);
        }
        id = d.get(b"Parent")?.as_reference()?;
    }
    Err("page tree".into())
}

fn add(doc: &mut Document, c: &Change) -> Result<ObjectId> {
    let page = *doc.get_pages().get(&c.page.unwrap_or(1)).ok_or("page")?;
    let x = c.x.ok_or("x")?;
    let y = c.y.ok_or("y")?;
    let right = x + c.width.unwrap_or(180);
    let top = y + 22;
    let [left, bottom, r, t] = media_box(doc, page)?;
    require(left <= x as f64 && bottom <= y as f64 && right as f64 <= r && top as f64 <= t)?;
    let mut ids = annotations(doc, page)?;
    for &id in &ids {
        let [a, b, c, d] = rectangle(doc.get_dictionary(id)?.get_deref(b"Rect", doc)?)?;
        require(a >= right as f64 || b >= top as f64 || c <= x as f64 || d <= y as f64)?;
    }
    let id = doc.try_add_object(dictionary! {
        "Type"=>"Annot","Subtype"=>"Widget","FT"=>"Tx","T"=>text_string(&c.target),"F"=>4,
        "Rect"=>vec![x.into(),y.into(),right.into(),top.into()],"P"=>page,
    })?;
    ids.push(id);
    doc.get_dictionary_mut(page)?.set("Annots", array(&ids));
    Ok(id)
}

/// How wide a letter of Helvetica is, from the space to `~`, in thousandths of its size.
const WIDTHS: [u16; 95] = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556,
    556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667,
    611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667,
    667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500,
    222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
];

fn width(text: &str) -> f64 {
    let one = |c: char| (c as usize).checked_sub(32).and_then(|i| WIDTHS.get(i));
    let sum: u32 = text
        .chars()
        .map(|c| u32::from(*one(c).unwrap_or(&667)))
        .sum();
    f64::from(sum) * 11. / 1000.
}

/// Break text into lines that fit. A word that is too long for one goes over its edge.
fn wrapped(text: &str, room: f64) -> Vec<String> {
    let mut lines = vec![];
    for part in text.replace("\r\n", "\n").split(['\r', '\n']) {
        let mut line = String::new();
        for word in part.split(' ') {
            if !line.is_empty() && width(&line) + width(" ") + width(word) > room {
                lines.push(std::mem::take(&mut line));
            } else if !line.is_empty() {
                line.push(' ');
            }
            line.push_str(word);
        }
        lines.push(line);
    }
    lines
}

/// What a field shows, by what kind of field it is.
fn appearance(field: &Dictionary, value: &str, [wide, high]: [f64; 2]) -> Result<Vec<Operation>> {
    let number = |key: &[u8]| field.get(key).and_then(Object::as_i64).unwrap_or(0);
    let (flags, longest) = (number(b"Ff"), number(b"MaxLen"));
    let letters = value.chars().count();
    require(longest <= 0 || letters as i64 <= longest)?;
    let middle = ((high - 11.) / 2.).max(0.) as i32;
    if flags & 1 << 12 != 0 {
        let mut all = vec![];
        for (i, line) in wrapped(value, wide - 4.).iter().enumerate() {
            all.extend(label(line, 2, high as i32 - 12 - 13 * i as i32, 11)?);
        }
        return Ok(all);
    }
    if flags & 1 << 13 != 0 {
        return label(&"*".repeat(letters), 2, middle, 11);
    }
    if flags & 1 << 24 != 0 && longest > 0 {
        let cell = wide / longest as f64;
        let mut all = vec![];
        for (i, c) in value.chars().enumerate() {
            let c = c.to_string();
            let x = cell * i as f64 + (cell - width(&c)) / 2.;
            all.extend(label(&c, x.max(0.) as i32, middle, 11)?);
        }
        return Ok(all);
    }
    label(
        &value.replace("\r\n", " ").replace(['\r', '\n', '\t'], " "),
        2,
        middle,
        11,
    )
}

fn set(doc: &mut Document, id: ObjectId, value: &str) -> Result<()> {
    let field = doc.get_dictionary(id)?;
    let [l, b, r, t] = rectangle(field.get_deref(b"Rect", doc)?)?;
    let operations = appearance(field, value, [r - l, t - b])?;
    let ap = doc.try_add_object(Stream::new(
        dictionary! {
            "Type"=>"XObject","Subtype"=>"Form","FormType"=>1,
            "BBox"=>vec![0.into(),0.into(),(r-l).into(),(t-b).into()],
            "Resources"=>dictionary!{"Font"=>dictionary!{"Helv"=>font()}}
        },
        Content { operations }.encode()?,
    ))?;
    let field = doc.get_dictionary_mut(id)?;
    for key in ["DV", "RV", "AP", "AS"] {
        field.remove(key.as_bytes());
    }
    field.set("DA", text_string("/Helv 11 Tf 0 g"));
    field.set("V", text_string(value));
    field.set("AP", dictionary! {"N"=>ap});
    Ok(())
}

fn edit_text(doc: &mut Document, target: &str, value: &str, optional: bool) -> Result<()> {
    let mut seen = false;
    let mut budget = MAX_BYTES;
    for page in doc.get_pages().into_values() {
        let mut data = vec![];
        for id in doc.get_page_contents(page) {
            let bytes = doc
                .get_object(id)?
                .as_stream()?
                .decompressed_content_with_limit(budget)?;
            budget = budget.checked_sub(bytes.len() + 1).ok_or("content size")?;
            data.extend(bytes);
            data.push(b'\n');
        }
        if data.is_empty() {
            continue;
        }
        let mut content = Content::decode_strict(&data)?;
        let mut changed = false;
        for op in &mut content.operations {
            if op.operator != "Tj" {
                continue;
            }
            let [operand] = op.operands.as_mut_slice() else {
                return Err("text operands".into());
            };
            let (old, _, bad) = WINDOWS_1252.decode(operand.as_str()?);
            require(!bad)?;
            if old.contains(target) && (!optional || old.trim() == target) {
                require(!seen && old.find(target) == old.rfind(target))?;
                *operand = literal(&old.replace(target, value))?;
                changed = true;
                seen = true;
            }
        }
        if changed {
            let stream = doc.try_add_object(Stream::new(dictionary! {}, content.encode()?))?;
            doc.get_dictionary_mut(page)?.set("Contents", stream);
        }
    }
    require(optional || seen)
}

/// Take a phrase out of what a string of the file says, and out of all that is in `object`.
fn scrub(object: &mut Object, target: &str) -> bool {
    let within = |dict: &mut Dictionary| {
        dict.iter_mut()
            .fold(false, |any, (_, value)| scrub(value, target) | any)
    };
    match object {
        Object::String(bytes, _) => {
            let said = decode_text_string(&Object::string_literal(bytes.clone()));
            let bare = WINDOWS_1252
                .decode_without_bom_handling(bytes)
                .0
                .into_owned();
            let Some(said) = [said.unwrap_or_default(), bare]
                .into_iter()
                .find(|s| s.contains(target))
            else {
                return false;
            };
            *object = text_string(&said.replace(target, MARKER));
            true
        }
        Object::Array(all) => all
            .iter_mut()
            .fold(false, |any, one| scrub(one, target) | any),
        Object::Dictionary(dict) => within(dict),
        Object::Stream(stream) => within(&mut stream.dict),
        _ => false,
    }
}

fn without_space(text: &str) -> String {
    text.chars().filter(|c| !c.is_whitespace()).collect()
}

/// Whether what these operations draw may still show the phrase, and take it out of what they say
/// beside that, such as the text for a screen reader.
fn draws(content: &mut Content<Vec<Operation>>, target: &str, changed: &mut bool) -> bool {
    let mut shown = String::new();
    for op in &mut content.operations {
        let text = matches!(op.operator.as_str(), "Tj" | "TJ" | "'" | "\"");
        for operand in &mut op.operands {
            if !text {
                *changed |= scrub(operand, target);
                continue;
            }
            let parts = match operand {
                Object::Array(parts) => parts.as_slice(),
                one => std::slice::from_ref(one),
            };
            for bytes in parts.iter().filter_map(|part| part.as_str().ok()) {
                shown.push_str(&WINDOWS_1252.decode_without_bom_handling(bytes).0);
            }
        }
    }
    without_space(&shown).contains(&without_space(target))
}

/// After a phrase was taken out of the page: also out of outlines, notes, field values and what the
/// file says for a screen reader. Fail where it may still be shown or held.
fn hide(doc: &mut Document, target: &str) -> Result<()> {
    let mut budget = MAX_BYTES;
    let pages: Vec<_> = doc.get_pages().into_values().collect();
    let contents: Vec<_> = pages
        .iter()
        .flat_map(|page| doc.get_page_contents(*page))
        .collect();
    for page in pages {
        let mut all = vec![];
        for id in doc.get_page_contents(page) {
            let stream = doc.get_object(id)?.as_stream()?;
            let bytes = stream.decompressed_content_with_limit(budget)?;
            budget = budget.checked_sub(bytes.len() + 1).ok_or("content size")?;
            all.extend(bytes);
            all.push(b'\n');
        }
        let mut content = Content::decode_strict(&all)?;
        let mut changed = false;
        require(!draws(&mut content, target, &mut changed))?;
        if changed {
            let stream = doc.try_add_object(Stream::new(dictionary! {}, content.encode()?))?;
            doc.get_dictionary_mut(page)?.set("Contents", stream);
        }
    }
    for (id, object) in &mut doc.objects {
        scrub(object, target);
        let Object::Stream(stream) = object else {
            continue;
        };
        if contents.contains(id) {
            continue; // looked at above; one that was replaced goes with the unused objects
        }
        let named = |key: &[u8], name: &[u8]| {
            let is = stream.dict.get(key).and_then(Object::as_name);
            is.is_ok_and(|n| n == name)
        };
        require(!named(b"Type", b"EmbeddedFile"))?;
        if named(b"Subtype", b"Image") {
            continue;
        }
        let bytes = stream.decompressed_content_with_limit(budget)?;
        budget = budget.checked_sub(bytes.len() + 1).ok_or("content size")?;
        if named(b"Subtype", b"Form") || stream.dict.has(b"PatternType") {
            let mut content = Content::decode_strict(&bytes)?;
            let mut changed = false;
            require(!draws(&mut content, target, &mut changed))?;
            if changed {
                stream.set_plain_content(content.encode()?);
            }
        } else {
            require(
                !bytes
                    .windows(target.len())
                    .any(|part| part == target.as_bytes()),
            )?;
        }
    }
    Ok(())
}

/// Text in the fonts' own codes is only seen by reading the pages as a viewer does.
fn unread(doc: &Document, target: &str) -> Result<()> {
    let pages: Vec<_> = doc.get_pages().into_keys().collect();
    let text = without_space(&doc.extract_text(&pages)?);
    require(!text.contains(&without_space(target)))
}

fn form_dict(doc: &Document, dict: &Dictionary, key: &[u8]) -> Result<Dictionary> {
    Ok(if dict.has(key) {
        dict.get_deref(key, doc)?.as_dict()?.clone()
    } else {
        Dictionary::new()
    })
}

fn rewrite(mut doc: Document, changes: &[Change]) -> Result<Vec<u8>> {
    let mut ids = fields(&doc)?;
    let mut widgets = false;
    for c in changes {
        if matches!(c.action, Action::Replace | Action::Redact) {
            edit_text(&mut doc, &c.target, c.value(), false)?;
            continue;
        }
        widgets = true;
        let found = find(&doc, &ids, &c.target)?;
        let id = if c.action == Action::Add {
            require(found.is_none())?;
            let id = add(&mut doc, c)?;
            ids.push(id);
            id
        } else {
            found.ok_or("field")?
        };
        let field = doc.get_dictionary(id)?;
        require(
            field.get(b"FT")?.as_name()? == b"Tx"
                && field.get(b"Subtype")?.as_name()? == b"Widget"
                && !field.has(b"Kids")
                && !field.has(b"AA")
                && !field.has(b"A"),
        )?;
        let mut owner = None;
        for page in doc.get_pages().into_values() {
            for annotation in annotations(&doc, page)? {
                if annotation == id {
                    require(owner.is_none())?;
                    owner = Some(page);
                }
            }
        }
        let page = owner.ok_or("widget page")?;
        if c.action == Action::Remove {
            ids.retain(|i| *i != id);
            let mut annots = annotations(&doc, page)?;
            annots.retain(|i| *i != id);
            doc.get_dictionary_mut(page)?.set("Annots", array(&annots));
            edit_text(&mut doc, &c.target, "", true)?;
        } else {
            set(&mut doc, id, c.value())?;
        }
    }
    if widgets {
        let mut form = form_dict(&doc, doc.catalog()?, b"AcroForm")?;
        let mut resources = form_dict(&doc, &form, b"DR")?;
        let mut fonts = form_dict(&doc, &resources, b"Font")?;
        if !fonts.has(b"Helv") {
            fonts.set("Helv", font());
        }
        resources.set("Font", fonts);
        form.set("DR", resources);
        form.set("DA", text_string("/Helv 11 Tf 0 g"));
        form.set("NeedAppearances", false);
        form.set("Fields", array(&ids));
        doc.catalog_mut()?.set("AcroForm", form);
    }
    // What programs keep of the file beside what it shows: descriptions, their own data, small pictures.
    for object in doc.objects.values_mut() {
        let dict = match object {
            Object::Dictionary(dict) => dict,
            Object::Stream(stream) => &mut stream.dict,
            _ => continue,
        };
        for key in ["Metadata", "PieceInfo", "Thumb"] {
            dict.remove(key.as_bytes());
        }
    }
    // Keep only the catalog as a root, including when rewriting an incremental PDF.
    doc.trailer = dictionary! {"Root"=>doc.trailer.get(b"Root")?.as_reference()?};
    doc.prune_objects();
    for change in changes.iter().filter(|c| c.action == Action::Redact) {
        hide(&mut doc, &change.target)?;
    }
    doc.prune_objects();
    let mut out = Vec::new();
    doc.save_to(&mut out)?;
    let saved = load(&out)?;
    let ids = fields(&saved)?;
    for change in changes {
        match change.action {
            Action::Remove => require(find(&saved, &ids, &change.target)?.is_none())?,
            Action::Add | Action::Set | Action::Clear => {
                let id = find(&saved, &ids, &change.target)?.ok_or("missing saved field")?;
                let widget = saved.get_dictionary(id)?;
                require(
                    decode_text_string(widget.get(b"V")?)? == change.value()
                        && widget.has(b"AP")
                        && !widget.has(b"DV"),
                )?;
            }
            Action::Redact => unread(&saved, &change.target)?,
            Action::Replace => {}
        }
    }
    Ok(out)
}
