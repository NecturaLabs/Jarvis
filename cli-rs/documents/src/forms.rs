//! Plain AcroForm text widgets and exact, unique Tj edits. Serialize a fresh
//! object graph so prior revisions and superseded appearances cannot survive.
use crate::{Action, Change, Create, MAX_BYTES, Result, matches, require};
use encoding_rs::WINDOWS_1252;
use lopdf::{
    Dictionary, Document, Encoding, LoadOptions, Object, ObjectId, Stream, StringFormat,
    content::{Content, Operation},
    decode_text_string, dictionary, text_string,
};
use std::collections::{BTreeMap, HashMap, HashSet};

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

/// What a page or a part of one draws. A few packed bytes can hold any number of operations, and each
/// takes a hundred times its size.
const MAX_DRAWN: usize = 8 * 1024 * 1024;

fn drawn(
    doc: &Document,
    streams: &[ObjectId],
    budget: &mut usize,
) -> Result<Content<Vec<Operation>>> {
    let mut data = vec![];
    for id in streams {
        let stream = doc.get_object(*id)?.as_stream()?;
        let bytes = stream.decompressed_content_with_limit(*budget)?;
        *budget = budget.checked_sub(bytes.len() + 1).ok_or("content size")?;
        data.extend(bytes);
        data.push(b'\n');
        require(data.len() <= MAX_DRAWN)?;
    }
    Ok(Content::decode_strict(&data)?)
}

fn draw(doc: &mut Document, page: ObjectId, content: &Content<Vec<Operation>>) -> Result<()> {
    let stream = doc.try_add_object(Stream::new(dictionary! {}, content.encode()?))?;
    doc.get_dictionary_mut(page)?.set("Contents", stream);
    Ok(())
}

fn edit_text(doc: &mut Document, target: &str, value: &str, optional: bool) -> Result<()> {
    let mut seen = false;
    let mut budget = MAX_BYTES;
    for page in doc.get_pages().into_values() {
        let streams = doc.get_page_contents(page);
        let mut content = drawn(doc, &streams, &mut budget)?;
        let mut changed = false;
        for op in &mut content.operations {
            if op.operator != "Tj" {
                continue;
            }
            let [operand] = op.operands.as_mut_slice() else {
                return Err("text operands".into());
            };
            let (old, bad) = WINDOWS_1252.decode_without_bom_handling(operand.as_str()?);
            require(!bad)?;
            if old.contains(target) && (!optional || old.trim() == target) {
                require(!seen && old.find(target) == old.rfind(target))?;
                *operand = literal(&old.replace(target, value))?;
                changed = true;
                seen = true;
            }
        }
        if changed {
            draw(doc, page, &content)?;
        }
    }
    require(optional || seen)
}

/// `%20` and the like as a link has them.
fn unescaped(text: &str) -> String {
    let mut bytes = vec![];
    let mut rest = text.as_bytes();
    while let Some((first, more)) = rest.split_first() {
        let code = more.get(..2).filter(|_| *first == b'%');
        let code = code.and_then(|two| u8::from_str_radix(std::str::from_utf8(two).ok()?, 16).ok());
        bytes.push(code.unwrap_or(*first));
        rest = if code.is_some() { &more[2..] } else { more };
    }
    String::from_utf8_lossy(&bytes).into_owned()
}

/// Take a phrase out of what a string of the file says, and out of all that is in `object`. A name
/// cannot be changed, as others may go by it. A plain word may be one of PDF's own.
fn scrub(object: &mut Object, target: &str) -> Result<bool> {
    let word = target.bytes().all(|b| b.is_ascii_alphabetic());
    let free = |name: &[u8]| {
        let said = [
            String::from_utf8_lossy(name),
            WINDOWS_1252.decode_without_bom_handling(name).0,
        ];
        require(word || said.iter().all(|s| matches::phrase(s, target).is_empty()))
    };
    let within = |dict: &mut Dictionary| {
        dict.iter_mut().try_fold(false, |any, (key, value)| {
            free(key)?;
            Ok(scrub(value, target)? | any)
        })
    };
    match object {
        Object::String(bytes, _) => {
            let said =
                decode_text_string(&Object::string_literal(bytes.clone())).unwrap_or_default();
            let bare = WINDOWS_1252
                .decode_without_bom_handling(bytes)
                .0
                .into_owned();
            // Some programs write UTF-8, which the format does not foresee.
            let plain = String::from_utf8(bytes.clone()).unwrap_or_default();
            let link = unescaped(if plain.is_empty() { &bare } else { &plain });
            for text in [said, plain, bare, link] {
                let spans = matches::phrase(&text, target);
                if !spans.is_empty() {
                    *object = text_string(&matches::masked(&text, &spans));
                    return Ok(true);
                }
            }
            Ok(false)
        }
        Object::Name(name) => free(name).map(|()| false),
        Object::Array(all) => all
            .iter_mut()
            .try_fold(false, |any, one| Ok(scrub(one, target)? | any)),
        Object::Dictionary(dict) => within(dict),
        Object::Stream(stream) => within(&mut stream.dict),
        _ => Ok(false),
    }
}

/// The strings that an operation shows.
fn shows(op: &Operation) -> impl Iterator<Item = &[u8]> {
    let text = matches!(op.operator.as_str(), "Tj" | "TJ" | "'" | "\"");
    let parts = op
        .operands
        .iter()
        .filter(move |_| text)
        .flat_map(|one| match one {
            Object::Array(parts) => parts.as_slice(),
            one => std::slice::from_ref(one),
        });
    parts.filter_map(|part| part.as_str().ok())
}

/// Whether what these operations draw may still show the phrase, and take it out of what they say
/// beside that, such as the text for a screen reader.
fn draws(content: &mut Content<Vec<Operation>>, target: &str, changed: &mut bool) -> Result<bool> {
    let mut shown = String::new();
    for op in &mut content.operations {
        let before = shown.len();
        for bytes in shows(op) {
            shown.push_str(&WINDOWS_1252.decode_without_bom_handling(bytes).0);
        }
        if shown.len() == before {
            for operand in &mut op.operands {
                *changed |= scrub(operand, target)?;
            }
        }
    }
    Ok(matches::bare(&shown).contains(&matches::bare(target)))
}

/// Whether a stream draws something: a part of a page, a note, a pattern.
fn is_part(stream: &Stream) -> bool {
    stream.dict.has(b"PatternType") || is_named(&stream.dict, b"Subtype", b"Form")
}

fn is_named(dict: &Dictionary, key: &[u8], name: &[u8]) -> bool {
    dict.get(key)
        .and_then(Object::as_name)
        .is_ok_and(|n| n == name)
}

/// After a phrase was taken out of the page: also out of outlines, notes, field values and what the
/// file says for a screen reader. Fail where it may still be shown or held.
fn hide(doc: &mut Document, target: &str) -> Result<()> {
    let mut budget = MAX_BYTES;
    let mut contents = HashSet::new();
    for page in doc.get_pages().into_values() {
        let streams = doc.get_page_contents(page);
        let mut content = drawn(doc, &streams, &mut budget)?;
        let mut changed = false;
        require(!draws(&mut content, target, &mut changed)?)?;
        if changed {
            draw(doc, page, &content)?;
        }
        contents.extend(streams);
    }
    for (id, object) in &mut doc.objects {
        scrub(object, target)?;
        let Object::Stream(stream) = object else {
            continue;
        };
        if contents.contains(id) {
            continue; // looked at above; one that was replaced goes with the unused objects
        }
        require(!is_named(&stream.dict, b"Type", b"EmbeddedFile"))?;
        if is_named(&stream.dict, b"Subtype", b"Image") {
            continue;
        }
        let bytes = stream.decompressed_content_with_limit(budget)?;
        budget = budget.checked_sub(bytes.len() + 1).ok_or("content size")?;
        if is_part(stream) {
            require(bytes.len() <= MAX_DRAWN)?;
            let mut content = Content::decode_strict(&bytes)?;
            let mut changed = false;
            require(!draws(&mut content, target, &mut changed)?)?;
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

/// What the numbers of a font mean, for each font that was met.
type Codes<'a> = HashMap<*const Dictionary, Encoding<'a>>;

fn is_composite(font: &Dictionary) -> bool {
    is_named(font, b"Subtype", b"Type0")
}

/// Fail where text in the fonts' own codes still shows the phrase, or where nobody can tell.
fn unread(doc: &Document, target: &str) -> Result<()> {
    let mut codes = Codes::new();
    let mut budget = MAX_BYTES;
    let target = matches::bare(target);
    for (_, page) in doc.get_pages() {
        let content = drawn(doc, &doc.get_page_contents(page), &mut budget)?;
        let fonts = doc.get_page_fonts(page)?;
        let shown = said(doc, &content, &fonts, &mut codes)?;
        require(!matches::bare(&shown).contains(&target))?;
    }
    let form = form_dict(doc, doc.catalog()?, b"AcroForm")?;
    let usual = form_dict(doc, &form_dict(doc, &form, b"DR")?, b"Font")?;
    for (id, object) in &doc.objects {
        let Object::Stream(stream) = object else {
            continue;
        };
        if !is_part(stream) {
            continue;
        }
        let content = drawn(doc, &[*id], &mut budget)?;
        let own = form_dict(doc, &stream.dict, b"Resources")?;
        let own = form_dict(doc, &own, b"Font")?;
        let mut fonts = BTreeMap::new();
        for (name, font) in usual.iter().chain(own.iter()) {
            // One that lies here and is no object of its own would be gone with this copy of its list.
            if let Ok(id) = font.as_reference() {
                fonts.insert(name.clone(), doc.get_dictionary(id)?);
            } else {
                require(!is_composite(font.as_dict()?))?;
            }
        }
        let shown = said(doc, &content, &fonts, &mut codes)?;
        require(!matches::bare(&shown).contains(&target))?;
    }
    Ok(())
}

/// The text that is drawn, read with the fonts it is drawn in.
fn said<'a>(
    doc: &'a Document,
    content: &Content<Vec<Operation>>,
    fonts: &BTreeMap<Vec<u8>, &'a Dictionary>,
    codes: &mut Codes<'a>,
) -> Result<String> {
    let mut shown = String::new();
    let mut font: Option<&Dictionary> = None;
    for op in &content.operations {
        if op.operator == "Tf" {
            let name = op.operands.first().ok_or("font")?.as_name()?;
            font = fonts.get(name).copied();
            if let Some(font) = font
                && !codes.contains_key(&std::ptr::from_ref(font))
            {
                let code = font.get_font_encoding_with_limit(doc, MAX_DRAWN)?;
                codes.insert(font, code);
            }
        }
        for bytes in shows(op) {
            let Some(font) = font else {
                shown.push_str(&WINDOWS_1252.decode_without_bom_handling(bytes).0);
                continue;
            };
            let code = &codes[&std::ptr::from_ref(font)];
            let known = matches!(code, Encoding::UnicodeMapEncoding(_))
                || matches!(code, Encoding::SimpleEncoding(name) if name.starts_with(b"Uni"));
            require(known || !is_composite(font))?;
            code.write_to_string(bytes, &mut shown)?;
        }
    }
    Ok(shown)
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
