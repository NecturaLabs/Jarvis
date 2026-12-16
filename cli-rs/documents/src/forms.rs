//! Plain AcroForm text widgets and exact, unique Tj edits. Serialize a fresh
//! object graph so prior revisions and superseded appearances cannot survive.
use crate::{Action, Change, Create, MAX_BYTES, Result, require};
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

fn set(doc: &mut Document, id: ObjectId, value: &str) -> Result<()> {
    let [l, b, r, t] = rectangle(doc.get_dictionary(id)?.get_deref(b"Rect", doc)?)?;
    let operations = label(value, 2, ((t - b - 11.) / 2.).max(0.) as i32, 11)?;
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
    doc.catalog_mut()?.remove(b"Metadata");
    // Keep only the catalog as a root, including when rewriting an incremental PDF.
    doc.trailer = dictionary! {"Root"=>doc.trailer.get(b"Root")?.as_reference()?};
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
            _ => {}
        }
    }
    Ok(out)
}
