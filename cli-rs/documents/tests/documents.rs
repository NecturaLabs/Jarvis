use jarvis_documents::{available, execute};
use lopdf::{Document, Object, Stream, decode_text_string, dictionary, text_string};
use serde_json::{Value, json};
use std::{
    fs,
    io::{Cursor, Read, Write},
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};
use tempfile::tempdir;
use zip::{ZipArchive, ZipWriter, write::SimpleFileOptions};

const W: &str = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
const REL: &str = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
const X: &str = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";

fn call(root: &Path, name: &str, args: Value) -> Value {
    execute(root, name, &args, &AtomicBool::new(false), &mut |_| {
        "once".into()
    })
}

fn created(root: &Path, output: &str) -> Value {
    let result = call(
        root,
        "create_document",
        json!({"title":"Intake & forms","output":output,
        "fields":[{"name":"Contact","value":"sample@example.org"},{"name":"Code","value":"Old"},
                  {"name":"City","value":"Prior"},{"name":"Plan","value":"Basic"}]}),
    );
    assert_eq!(result["ok"], true, "{result}");
    assert!(!result.to_string().contains("example.org"));
    result
}

fn edit(root: &Path, path: &str, output: &str, changes: Value) -> Value {
    call(
        root,
        "edit_document",
        json!({"path":path,"output":output,"changes":changes}),
    )
}

fn doc(root: &Path, name: &str, parts: &[(&str, &str)]) {
    let mut archive = ZipWriter::new(fs::File::create(root.join(name)).unwrap());
    for &(part, text) in [("[Content_Types].xml", "<Types/>")].iter().chain(parts) {
        archive
            .start_file(part, SimpleFileOptions::default())
            .unwrap();
        archive.write_all(text.as_bytes()).unwrap();
    }
    archive.finish().unwrap();
}

fn xml(root: &Path, path: &str) -> String {
    let mut file = ZipArchive::new(Cursor::new(fs::read(root.join(path)).unwrap())).unwrap();
    let mut out = String::new();
    for i in 0..file.len() {
        file.by_index(i).unwrap().read_to_string(&mut out).unwrap();
    }
    out
}

#[test]
fn names_and_one_private_approval() {
    for name in [
        "create_document",
        "edit_document",
        "redact_docx",
        "redact_xlsx",
    ] {
        assert!(available(name));
    }
    assert!(!available("redact_csv"));
    let root = tempdir().unwrap();
    let args = json!({"title":"title","output":"dir/form.docx","fields":[{"name":"Code","value":"secret"}]});
    for reply in ["deny", "yes", "all", "once"] {
        let mut prompts = vec![];
        let result = execute(
            root.path(),
            "create_document",
            &args,
            &AtomicBool::new(false),
            &mut |payload| {
                prompts.push(payload);
                reply.to_owned()
            },
        );
        assert_eq!(prompts.len(), 1);
        let p = &prompts[0];
        assert_eq!(p["kind"], "document");
        assert_eq!(p["path"], args["output"]);
        assert_eq!(p["choices"], json!(["deny", "once"]));
        assert!(p["text"].as_str().unwrap().contains("secret"));
        assert!(!result.to_string().contains("secret"));
        assert_eq!(result["ok"], reply == "once");
        assert_eq!(root.path().join("dir/form.docx").exists(), reply == "once");
        if reply != "once" {
            assert_eq!(result["reason"], "denied");
        }
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(root.path().join("dir/form.docx"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
    }
}

#[test]
fn revisions_cancellation_and_destination_collisions() {
    for event in ["change", "replace", "collision", "parent", "cancel"] {
        let dir = tempdir().unwrap();
        let root = dir.path();
        created(root, "src.docx");
        fs::create_dir(root.join("sub")).unwrap();
        let src = root.join("src.docx");
        let dest = root.join("sub/new.docx");
        let cancel = AtomicBool::new(false);
        let args = json!({"path":"src.docx","output":"sub/new.docx","fields":["email"]});
        let result = execute(root, "redact_docx", &args, &cancel, &mut |_| {
            match event {
                "change" => fs::write(&src, b"changed").unwrap(),
                "replace" => {
                    fs::rename(&src, root.join("orig")).unwrap();
                    fs::copy(root.join("orig"), &src).unwrap();
                }
                "collision" => fs::write(&dest, b"keep").unwrap(),
                #[cfg(unix)]
                "parent" => {
                    fs::rename(root.join("sub"), root.join("old")).unwrap();
                    fs::create_dir(root.join("sub")).unwrap();
                }
                #[cfg(windows)]
                "parent" => {
                    // Holding the directory without FILE_SHARE_DELETE prevents
                    // replacement in the first place.
                    assert!(fs::rename(root.join("sub"), root.join("old")).is_err());
                    return "deny".into();
                }
                _ => cancel.store(true, Ordering::Release),
            }
            "once".into()
        });
        assert_eq!(result["ok"], false, "{event}");
        if event == "collision" {
            assert_eq!(fs::read(dest).unwrap(), b"keep");
        } else {
            assert!(!dest.exists());
        }
        assert_eq!(
            fs::read_dir(root.join("sub")).unwrap().count(),
            usize::from(event == "collision")
        );
    }
}

#[test]
fn refuses_bad_inputs_before_approval() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.docx");
    let src = root.join("src.docx");
    fs::hard_link(&src, root.join("linked.docx")).unwrap();
    fs::File::create(root.join("big.docx"))
        .unwrap()
        .set_len(16 * 1024 * 1024 + 1)
        .unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(root, root.join("alias")).unwrap();
    #[cfg(windows)]
    fs::write(root.join("alias"), b"not a directory").unwrap();
    for (path, output) in [
        ("src.docx", "out.docx"),
        ("big.docx", "out.docx"),
        ("alias/src.docx", "out.docx"),
        ("../src.docx", "out.docx"),
        ("/src.docx", "out.docx"),
    ] {
        let result = execute(
            root,
            "redact_docx",
            &json!({"path":path,"output":output,"fields":["email"]}),
            &AtomicBool::new(false),
            &mut |_| panic!("unexpected approval"),
        );
        assert_eq!(result["ok"], false);
        assert!(!root.join(output).exists());
    }
    for output in [
        "../out.docx",
        "a/../out.docx",
        "/out.docx",
        "src.docx",
        ".jarvis/t.docx",
        ".AGENTS./a.docx",
        "AGENTS.md/t.docx",
        "alias/test.docx",
        "form.doc",
        "a\\b.pdf",
    ] {
        let result = execute(
            root,
            "create_document",
            &json!({"output":output,"title":"Title","fields":[{"name":"A"}]}),
            &AtomicBool::new(false),
            &mut |_| panic!("unexpected approval"),
        );
        assert_eq!(result["ok"], false, "{output}");
    }
}

#[test]
fn rejects_invalid_batches_and_format_mismatches() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.docx");
    for changes in [
        json!([]),
        json!([{"action":"clear","target":"City","value":"bad"}]),
        json!([{"action":"set","target":"City"}]),
        json!([{"action":"clear","target":"City","value":null}]),
        json!([{"action":"add","target":"City"}]),
        json!([{"action":"add","target":"A","page":0}]),
        json!([{"action":"set","target":"City","value":"x".repeat(513)}]),
        json!([{"action":"clear","target":"City","unexpected":"key"}]),
        json!(vec![json!({"action":"clear","target":"City"}); 33]),
    ] {
        assert_eq!(edit(root, "src.docx", "bad.docx", changes)["ok"], false);
    }
    for args in [
        json!({"title":"T","output":"bad.docx","fields":[{"name":"n"},{"name":"n"}]}),
        json!({"title":"T","output":"bad.docx","fields":(0..17).map(|i|json!({"name":i.to_string()})).collect::<Vec<_>>()}),
    ] {
        assert_eq!(call(root, "create_document", args)["ok"], false);
    }
    for (tool, output, fields) in [
        ("redact_pdf", "bad.docx", json!(["email"])),
        ("redact_docx", "bad.xlsx", json!(["email"])),
        ("redact_docx", "bad.docx", json!(["email", "phone"])),
        ("redact_docx", "bad.docx", json!(["address"])),
    ] {
        assert_eq!(
            call(
                root,
                tool,
                json!({"path":"src.docx","output":output,"fields":fields})
            )["ok"],
            false
        );
        assert!(!root.join(output).exists());
    }
}

#[test]
fn create_and_edit_word_table() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.docx");
    let before = fs::read(root.join("src.docx")).unwrap();
    let result = edit(
        root,
        "src.docx",
        "new.DOCX",
        json!([
        {"action":"set","target":"City","value":"Town & <here>"},
        {"action":"clear","target":"Plan"},{"action":"remove","target":"Code"},
        {"action":"add","target":"Visit","value":"Tuesday"},{"action":"replace","target":"Intake","value":"New"},
        {"action":"redact","target":"sample@example.org"}]),
    );
    assert_eq!(result["ok"], true, "{result}");
    assert_eq!(before, fs::read(root.join("src.docx")).unwrap());
    let text = xml(root, "new.DOCX");
    for value in [
        "New &amp; forms",
        "Town &amp; &lt;here&gt;",
        "Visit",
        "Tuesday",
        "Plan",
        "[REDACTED]",
    ] {
        assert!(text.contains(value), "{value}");
    }
    for value in ["Basic", "Code", "Old", "Prior", "@example.org"] {
        assert!(!text.contains(value));
    }
}

#[test]
fn word_redacts_runs_stories_and_scrubs_properties() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let story = format!(
        r#"<w:document xmlns:w="{W}"><w:p><w:r><w:t>Call (212) 55</w:t></w:r><w:r><w:b/><w:t>5-0147 today. File MRN-12345</w:t></w:r></w:p></w:document>"#
    );
    doc(
        root,
        "src.docx",
        &[
            ("word/document.xml", &story),
            ("word/header1.xml", &story),
            ("word/footer1.xml", &story),
            ("word/footnotes.xml", &story),
            ("word/comments.xml", &story),
            ("docProps/core.xml", "<owner>private</owner>"),
        ],
    );
    let result = call(
        root,
        "redact_docx",
        json!({"path":"src.docx","output":"new.docx","fields":["phone","record_number"]}),
    );
    assert_eq!(result["ok"], true, "{result}");
    assert_eq!(result["counts"], json!({"phone":5,"record_number":5}));
    let text = xml(root, "new.docx");
    assert_eq!(text.matches("[REDACTED]").count(), 10);
    assert_eq!(text.matches("<w:b").count(), 5);
    for token in ["private", "212", "0147", "12345"] {
        assert!(!text.contains(token));
    }
    assert_eq!(
        edit(
            root,
            "src.docx",
            "bad.docx",
            json!([{"action":"redact","target":"Call"}])
        )["ok"],
        false
    );
}

#[test]
fn office_rejects_unsupported_parts_and_dtd() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let main = format!(
        r#"<w:document xmlns:w="{W}"><w:p><w:r><w:t>2125550147</w:t></w:r></w:p></w:document>"#
    );
    for unexpected in [
        ("word/media/image1.png", "<x/>"),
        ("word/vbaProject.bin", "<x/>"),
        ("word/comments.xml", "<bad>"),
        ("word/footnotes.xml", "<!DOCTYPE d><d/>"),
        (
            "word/_rels/document.xml.rels",
            r#"<Relationships><Relationship TargetMode="External"/></Relationships>"#,
        ),
        (
            "word/footer1.xml",
            r#"<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:del/></w:ftr>"#,
        ),
    ] {
        doc(
            root,
            "src.docx",
            &[("word/document.xml", &main), unexpected],
        );
        assert_eq!(
            call(
                root,
                "redact_docx",
                json!({"path":"src.docx","output":"bad.docx","fields":["phone"]})
            )["ok"],
            false
        );
        assert!(!root.join("bad.docx").exists());
    }
}

#[test]
fn workbook_edits_addresses_as_data_and_aborts_invalid_batches() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.xlsx");
    for addr in [
        "Unknown!A1",
        "Sheet1!A1",
        "Sheet1!A9999999",
        "Sheet1!XFE4",
        "Sheet1!A0",
    ] {
        let result = edit(
            root,
            "src.xlsx",
            "bad.xlsx",
            json!([{"action":"clear","target":"Sheet1!B2"},{"action":"add","target":addr,"value":"text"}]),
        );
        assert_eq!(result["ok"], false);
        assert!(!root.join("bad.xlsx").exists());
    }
    let result = edit(
        root,
        "src.xlsx",
        "new.xlsx",
        json!([
        {"action":"redact","target":"Sheet1!B2"},{"action":"clear","target":"Sheet1!B3"},
        {"action":"remove","target":"Sheet1!B4"},{"action":"set","target":"Sheet1!B5","value":"changed"},
        {"action":"add","target":"Sheet1!A7","value":"42"},{"action":"add","target":"Sheet1!B7","value":"=A1"}]),
    );
    assert_eq!(result["ok"], true, "{result}");
    let text = xml(root, "new.xlsx");
    for token in [">=A1<", "[REDACTED]", ">changed<", "<v>42</v>", "B3"] {
        assert!(text.contains(token), "{token}");
    }
    for token in ["<f>", "B4", "Prior", "Old", "@example.org"] {
        assert!(!text.contains(token));
    }
}

#[test]
fn workbook_redacts_shared_hidden_and_comments_and_refuses_formula_literals() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let sheet = format!(
        r#"<worksheet xmlns="{X}"><sheetData><row r="1"><c r="A1" t="str"><v>Date of birth</v></c></row>
    <row r="2"><c r="A2" s="4"><v>32356</v></c><c r="B2" t="s"><v>0</v></c>
    <c r="C2" t="inlineStr"><is><t>Call 212 555 0110 now</t></is></c>
    <c r="D2"><f>SUM(E2:E4)</f><v>75</v></c></row></sheetData></worksheet>"#
    );
    for literal in [true, false] {
        let src = if literal {
            sheet.replace("SUM(E2:E4)", r#""literal""#)
        } else {
            sheet.clone()
        };
        doc(
            root,
            "src.xlsx",
            &[
                (
                    "xl/workbook.xml",
                    &format!(
                        r#"<workbook xmlns="{X}"><sheets><sheet name="Main"/><sheet name="Archive" state="hidden"/></sheets></workbook>"#
                    ),
                ),
                ("xl/worksheets/sheet1.xml", &sheet),
                ("xl/worksheets/sheet2.xml", &src),
                (
                    "xl/sharedStrings.xml",
                    &format!(
                        r#"<sst xmlns="{X}"><si><t>a@example.org</t></si><si><t>stale</t></si></sst>"#
                    ),
                ),
                (
                    "xl/comments1.xml",
                    &format!(
                        r#"<comments xmlns="{X}"><comment><text><t>212-555-0190</t></text></comment></comments>"#
                    ),
                ),
            ],
        );
        let result = call(
            root,
            "redact_xlsx",
            json!({"path":"src.xlsx","output":"clean.xlsx","fields":["phone","date_of_birth","email"]}),
        );
        assert_eq!(result["ok"], !literal, "{result}");
        assert_eq!(root.join("clean.xlsx").exists(), !literal);
        if !literal {
            assert_eq!(
                result["counts"],
                json!({"phone":3,"email":2,"date_of_birth":2})
            );
        }
    }
    let text = xml(root, "clean.xlsx");
    for token in ["stale", "@example.org", "32356", "555"] {
        assert!(!text.contains(token));
    }
    for token in ["SUM(E2:E4)", "Call [REDACTED] now", r#"s="4""#] {
        assert_eq!(text.matches(token).count(), 2);
    }
    assert!(text.contains(r#"state="hidden""#));
}

#[test]
fn pdf_forms_have_real_appearances_and_prune_old_content() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.pdf");
    let result = edit(
        root,
        "src.pdf",
        "new.pdf",
        json!([{"action":"remove","target":"Code"},
          {"action":"clear","target":"City"},{"action":"set","target":"Plan","value":"Friday"},
          {"action":"add","target":"New","value":"OK","page":1,"x":60,"y":40},
          {"action":"redact","target":"Intake"},{"action":"replace","target":"forms","value":"form"}]),
    );
    assert_eq!(result["ok"], true, "{result}");
    let bytes = fs::read(root.join("new.pdf")).unwrap();
    let pdf = Document::load_mem(&bytes).unwrap();
    let text = pdf.extract_text(&[1]).unwrap();
    assert!(text.contains("[REDACTED] & form"), "{text}");
    assert!(!text.contains("Code"));
    let page = pdf.get_pages()[&1];
    let annotations = pdf
        .get_dictionary(page)
        .unwrap()
        .get(b"Annots")
        .unwrap()
        .as_array()
        .unwrap();
    assert_eq!(annotations.len(), 4);
    let mut values = serde_json::Map::new();
    for annotation in annotations {
        let widget = pdf
            .get_dictionary(annotation.as_reference().unwrap())
            .unwrap();
        assert!(!widget.has(b"DV"));
        let name = decode_text_string(widget.get(b"T").unwrap()).unwrap();
        let value = decode_text_string(widget.get(b"V").unwrap()).unwrap();
        let ap = widget
            .get(b"AP")
            .unwrap()
            .as_dict()
            .unwrap()
            .get(b"N")
            .unwrap()
            .as_reference()
            .unwrap();
        assert!(pdf.get_object(ap).unwrap().as_stream().is_ok());
        values.insert(name, json!(value));
    }
    assert_eq!(
        json!(values),
        json!({"Contact":"sample@example.org","City":"","Plan":"Friday","New":"OK"})
    );
    for old in ["Old", "Prior", "Basic"] {
        assert!(!bytes.windows(old.len()).any(|b| b == old.as_bytes()));
    }
}

#[test]
fn pdf_unsafe_add_ambiguous_match_and_active_catalog_fail_closed() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.pdf");
    for change in [
        json!({"action":"add","target":"Next","x":233,"y":656}),
        json!({"action":"add","target":"Next","x":590,"y":60}),
        json!({"action":"add","target":"City","x":50,"y":40}),
        json!({"action":"add","target":"Next","x":50,"y":40,"page":2}),
        json!({"action":"remove","target":"Missing"}),
        json!({"action":"redact","target":"o"}),
    ] {
        assert_eq!(
            edit(root, "src.pdf", "bad.pdf", json!([change]))["ok"],
            false
        );
    }
    let mut pdf = Document::load(root.join("src.pdf")).unwrap();
    pdf.catalog_mut()
        .unwrap()
        .set("OpenAction", Object::Dictionary(dictionary! {}));
    pdf.save(root.join("active.pdf")).unwrap();
    assert_eq!(
        edit(
            root,
            "active.pdf",
            "bad.pdf",
            json!([{"action":"clear","target":"City"}])
        )["ok"],
        false
    );
    assert!(!root.join("bad.pdf").exists());
}

#[cfg(target_os = "linux")]
#[test]
fn isolated_poppler_rasterizes_masks_and_rejects_image_inputs() {
    if !available("redact_pdf") {
        assert!(
            [
                "bwrap",
                "prlimit",
                "pdffonts",
                "pdftotext",
                "pdftoppm",
                "pdfimages"
            ]
            .iter()
            .any(|name| {
                use std::os::unix::fs::PermissionsExt;
                let path = Path::new("/usr/bin").join(name);
                !path.is_file() || path.metadata().unwrap().permissions().mode() & 0o111 == 0
            })
        );
        let dir = tempdir().unwrap();
        let result = execute(
            dir.path(),
            "redact_pdf",
            &json!({"path":"src.pdf","output":"out.pdf","fields":["email"]}),
            &AtomicBool::new(false),
            &mut |_| panic!("unavailable tool prompted"),
        );
        assert_eq!(result["ok"], false);
        return;
    }
    let dir = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.pdf");
    let result = call(
        root,
        "redact_pdf",
        json!({"path":"src.pdf","output":"clean.pdf","fields":["email"]}),
    );
    assert_eq!(result["ok"], true, "{result}");
    assert_eq!(result["counts"], json!({"email":1}));
    let pdf = Document::load(root.join("clean.pdf")).unwrap();
    assert!(
        !pdf.get_dictionary(pdf.get_pages()[&1])
            .unwrap()
            .has(b"Annots")
    );
    assert!(!pdf.trailer.has(b"Info"));
    let image = pdf
        .objects
        .values()
        .filter_map(|o| o.as_stream().ok())
        .find(|s| s.dict.get(b"Subtype").and_then(Object::as_name).ok() == Some(b"Image"))
        .unwrap();
    let pixels = image.decompressed_content().unwrap();
    assert!(
        pixels
            .as_chunks::<3>()
            .0
            .iter()
            .filter(|p| **p == [24, 46, 70])
            .count()
            > 300
    );
    assert_eq!(
        call(
            root,
            "redact_pdf",
            json!({"path":"clean.pdf","output":"bad.pdf","fields":["email"]})
        )["ok"],
        false
    );
    assert!(!root.join("bad.pdf").exists());
    // Slanted text comes in pieces, and a font that numbers its glyphs says nothing of what they are.
    let straight = "BT /F 12 Tf 54 700 Td (Write a@example.org) Tj ET";
    let slanted = "q .7 .7 -.7 .7 200 200 cm BT /F 24 Tf 0 0 Td";
    let coded = [(50, coded_font(None)), (51, descendant())];
    for (text, objects, ok) in [
        (straight.to_owned(), &coded[..0], true),
        (format!("{straight} {slanted} (DRAFT) Tj ET Q"), &[], true),
        (
            format!("{straight} {slanted} (b@example.org) Tj ET Q"),
            &[],
            false,
        ),
        (
            format!("{straight} BT /G 12 Tf 54 600 Td <0001000200030004> Tj ET"),
            &coded,
            false,
        ),
        (
            format!("{straight} BT /G 12 Tf 54 600 Td <0024002500260027> Tj ET"),
            &coded,
            false,
        ),
    ] {
        let dir = tempdir().unwrap();
        page(dir.path(), &text, objects, &[], &[]);
        let asked = json!({"path":"in.pdf","output":"out.pdf","fields":["email"]});
        assert_eq!(call(dir.path(), "redact_pdf", asked)["ok"], ok, "{text}");
    }
}

/// A font that writes its glyphs by number. `letters` is what the numbers from 1 on say.
fn coded_font(letters: Option<(&str, u32)>) -> Object {
    let mut font = dictionary! {"Type"=>"Font","Subtype"=>"Type0","BaseFont"=>"Some","Encoding"=>"Identity-H",
    "DescendantFonts"=>vec![(51, 0).into()]};
    if let Some((_, id)) = letters {
        font.set("ToUnicode", (id, 0));
    }
    font.into()
}

fn descendant() -> Object {
    let system = dictionary! {"Registry"=>Object::string_literal("Adobe"),"Ordering"=>Object::string_literal("Identity"),"Supplement"=>0};
    dictionary! {"Type"=>"Font","Subtype"=>"CIDFontType2","BaseFont"=>"Some","CIDSystemInfo"=>system,"DW"=>600}.into()
}

#[test]
fn a_phrase_in_the_numbers_of_a_font_or_in_a_name_is_not_passed_over() {
    const SAYS: &str = "BT /F 12 Tf 54 700 Td (Here is Mira Stern) Tj ET";
    let letters = "Mira Stern";
    let map: String = (1..)
        .zip(letters.chars())
        .map(|(n, c)| format!("<{n:04x}> <{:04x}>\n", c as u32))
        .collect();
    let map = format!(
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /X def\n1 begincodespacerange\n<0000> <ffff>\nendcodespacerange\n{} beginbfchar\n{map}endbfchar\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend",
        letters.len()
    );
    let numbers: String = (1..=letters.len()).map(|n| format!("{n:04x}")).collect();
    let coded = format!("BT /G 12 Tf 54 600 Td <{numbers}> Tj ET");
    let part = |kind: (&str, Object)| {
        let own = dictionary! {"Font"=>dictionary!{"G"=>(50, 0)}};
        let size: Vec<Object> = vec![0.into(), 0.into(), 612.into(), 792.into()];
        let mut dict = dictionary! {"BBox"=>size,"Resources"=>own};
        dict.set(kind.0, kind.1);
        Object::from(Stream::new(dict, coded.clone().into_bytes()))
    };
    let look = dictionary! {"Type"=>"Annot","Subtype"=>"Stamp","AP"=>dictionary!{"N"=>(53, 0)},
    "Rect"=>vec![9.into(),9.into(),90.into(),90.into()]};
    let link = |to: &str| {
        let act = dictionary! {"S"=>"URI","URI"=>Object::string_literal(to)};
        Object::from(
            dictionary! {"Type"=>"Annot","Subtype"=>"Link","A"=>act,"Rect"=>vec![9.into(),9.into(),90.into(),90.into()]},
        )
    };
    let known = coded_font(Some((letters, 52)));
    let with = |font: &Object, more: Vec<Object>| {
        let map = Stream::new(dictionary! {}, map.clone().into_bytes());
        [vec![font.clone(), descendant(), map.into()], more].concat()
    };
    type On<'a> = &'a [(&'a str, u32)];
    type Case<'a> = (&'a str, String, Vec<Object>, On<'a>, On<'a>, bool);
    let cases: [Case; 9] = [
        (
            "a page",
            format!("{SAYS} {coded}"),
            with(&known, vec![]),
            &[],
            &[],
            false,
        ),
        (
            "nobody can read it",
            format!("{SAYS} {coded}"),
            with(&coded_font(None), vec![]),
            &[],
            &[],
            false,
        ),
        (
            "other words",
            format!("{SAYS} BT /G 12 Tf 9 9 Td <00010002> Tj ET"),
            with(&known, vec![]),
            &[],
            &[],
            true,
        ),
        (
            "a note",
            SAYS.into(),
            with(&known, vec![part(("Subtype", "Form".into())), look.into()]),
            &[("Annots", 54)],
            &[],
            false,
        ),
        (
            "a pattern",
            SAYS.into(),
            with(&known, vec![part(("PatternType", 1.into()))]),
            &[("Some", 53)],
            &[],
            false,
        ),
        (
            "a name",
            SAYS.into(),
            vec![dictionary! {"Mira Stern"=>1}.into()],
            &[],
            &[("Dests", 50)],
            false,
        ),
        (
            "a name of a mark",
            format!("/Mira#20Stern BMC EMC {SAYS}"),
            vec![],
            &[],
            &[],
            false,
        ),
        (
            "a link",
            SAYS.into(),
            vec![link("https://example.org/?q=Mira%20Stern&n=1")],
            &[("Annots", 50)],
            &[],
            true,
        ),
        (
            "another space",
            SAYS.into(),
            vec![link("Mira\u{a0}Stern")],
            &[("Annots", 50)],
            &[],
            true,
        ),
    ];
    for (name, text, objects, on_page, top, ok) in cases {
        let dir = tempdir().unwrap();
        let root = dir.path();
        let objects: Vec<_> = (50..).zip(objects).collect();
        page(root, &text, &objects, on_page, top);
        let redacted = json!([{"action":"redact","target":"Mira Stern"}]);
        let result = edit(root, "in.pdf", "out.pdf", redacted);
        assert_eq!(result["ok"], ok, "{name}: {result}");
        if ok {
            let left = everything(root, "out.pdf");
            assert!(!left.contains("Stern"), "{name}: {left}");
        }
    }
}

#[test]
fn structured_items_only_and_cancel_before_inspecting_paths() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let args = json!({"title":"Title","fields":[["Label","raw"]],"output":"bad.docx"});
    let result = execute(
        root,
        "create_document",
        &args,
        &AtomicBool::new(false),
        &mut |_| panic!("invalid fields prompted"),
    );
    assert_eq!(result["ok"], false);
    let cancelled = AtomicBool::new(true);
    let result = execute(
        root,
        "create_document",
        &json!({"title":"Title","fields":[{"name":"Label"}],"output":"bad.docx"}),
        &cancelled,
        &mut |_| panic!("cancelled request prompted"),
    );
    assert_eq!(result["reason"], "cancelled");
    assert!(!root.join("bad.docx").exists());
}

#[test]
fn automatic_redaction_handles_international_numbers_labels_and_unicode_runs() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let content = format!(
        r#"<w:document xmlns:w="{W}"><w:p><w:r><w:t>Résumé +1234567890123 and </w:t></w:r><w:r><w:t>ötest@</w:t></w:r><w:r><w:t>example.org. Visit 03 Mar 2026</w:t></w:r></w:p>
       <w:tbl><w:tr><w:tc><w:p><w:r><w:t>DOB:</w:t></w:r></w:p></w:tc>
       <w:tc><w:p><w:r><w:t>12 Mar 1986</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:document>"#
    );
    doc(root, "src.docx", &[("word/document.xml", &content)]);
    let result = call(
        root,
        "redact_docx",
        json!({"path":"src.docx","output":"clean.docx","fields":["email","date_of_birth","phone"]}),
    );
    assert_eq!(
        result["counts"],
        json!({"phone":1,"date_of_birth":1,"email":1}),
        "{result}"
    );
    let contents = xml(root, "clean.docx");
    for token in ["1986", "123456789", "@example", "ötest"] {
        assert!(!contents.contains(token));
    }
    assert!(contents.contains("Résumé [REDACTED] and "));
    assert!(contents.contains("Visit 03 Mar 2026"));
}

#[test]
fn workbook_removes_formula_cache_and_updates_only_referenced_sheet() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let book = format!(
        r#"<workbook xmlns="{X}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Main" r:id="r1"/><sheet name="Notes" r:id="r2"/></sheets><calcPr/></workbook>"#
    );
    let sheet = format!(
        r#"<worksheet xmlns="{X}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="str"><f>A1</f><v>stale</v></c></row></sheetData></worksheet>"#
    );
    let shared = format!(r#"<sst xmlns="{X}"><si><t>sharedValue</t></si></sst>"#);
    let rels = r#"<Relationships><Relationship Id="r1" Target="/xl/worksheets/sheet2.xml"/><Relationship Id="r2" Target="worksheets/sheet1.xml"/></Relationships>"#;
    doc(
        root,
        "source.xlsx",
        &[
            ("xl/workbook.xml", &book),
            ("xl/sharedStrings.xml", &shared),
            ("xl/_rels/workbook.xml.rels", rels),
            ("xl/worksheets/sheet1.xml", &sheet),
            ("xl/worksheets/sheet2.xml", &sheet),
        ],
    );
    let result = edit(
        root,
        "source.xlsx",
        "copy.xlsx",
        json!([{"action":"set","target":"Notes!A1","value":"changed"}]),
    );
    assert_eq!(result["ok"], true, "{result}");
    let body = xml(root, "copy.xlsx");
    assert!(body.contains("sharedValue"));
    assert_eq!(body.matches("<f>A1</f>").count(), 2);
    assert!(!body.contains("stale"));
    assert!(body.contains(r#"fullCalcOnLoad="1""#));
    let mut z = ZipArchive::new(fs::File::open(root.join("copy.xlsx")).unwrap()).unwrap();
    let mut sheet = String::new();
    z.by_name("xl/worksheets/sheet1.xml")
        .unwrap()
        .read_to_string(&mut sheet)
        .unwrap();
    assert!(sheet.contains("changed"));
}

#[test]
fn office_refuses_oversized_spans_parts_and_expansion() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let main = format!(
        r#"<w:document xmlns:w="{W}"><w:p><w:r><w:t>2125550147</w:t></w:r></w:p></w:document>"#
    );
    let mut huge = main.replace("2125550147", &format!("2125550147 {}", "z".repeat(32768)));
    for pass in 0..3 {
        match pass {
            0 => doc(root, "src.docx", &[("word/document.xml", &huge)]),
            1 => {
                let names = (1..=255)
                    .map(|i| format!("word/header{i}.xml"))
                    .collect::<Vec<_>>();
                let mut parts = names
                    .iter()
                    .map(|s| (s.as_str(), "<hdr/>"))
                    .collect::<Vec<_>>();
                parts.push(("word/document.xml", &main));
                doc(root, "src.docx", &parts);
            }
            _ => {
                huge = format!("<x>{}</x>", " ".repeat(16 * 1024 * 1024));
                doc(
                    root,
                    "src.docx",
                    &[("word/document.xml", &main), ("word/styles.xml", &huge)],
                );
            }
        }
        assert!(fs::metadata(root.join("src.docx")).unwrap().len() < 16 * 1024 * 1024);
        let result = call(
            root,
            "redact_docx",
            json!({"path":"src.docx","output":"bad.docx","fields":["phone"]}),
        );
        assert_eq!(result["ok"], false, "{pass}");
        assert!(!root.join("bad.docx").exists());
    }
}

#[cfg(unix)]
#[test]
fn links_and_replaced_parents_are_never_followed() {
    use std::os::unix::fs::symlink;
    let dir = tempdir().unwrap();
    let other = tempdir().unwrap();
    let root = dir.path();
    created(root, "src.docx");
    symlink("src.docx", root.join("linked.docx")).unwrap();
    symlink("missing", root.join("dangling.docx")).unwrap();
    for (src, out) in [("linked.docx", "bad.docx"), ("src.docx", "dangling.docx")] {
        let result = execute(
            root,
            "redact_docx",
            &json!({"path":src,"output":out,"fields":["email"]}),
            &AtomicBool::new(false),
            &mut |_| panic!("unexpected approval"),
        );
        assert_eq!(result["ok"], false);
    }
    fs::create_dir(root.join("folder")).unwrap();
    let result = execute(
        root,
        "redact_docx",
        &json!({"path":"src.docx","output":"folder/output.docx","fields":["email"]}),
        &AtomicBool::new(false),
        &mut |_| {
            fs::rename(root.join("folder"), root.join("previous")).unwrap();
            symlink(other.path(), root.join("folder")).unwrap();
            "once".to_string()
        },
    );
    assert_eq!(result["ok"], false);
    assert!(!other.path().join("output.docx").exists());
    assert!(!root.join("previous/output.docx").exists());
}

#[test]
fn generated_workbook_redacts_values_next_to_labels() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let result = call(
        root,
        "create_document",
        json!({"output":"form.xlsx","title":"Form","fields":[
        {"name":"DOB","value":"12 Mar 1986"},{"name":"MRN","value":"AB-72612"},
        {"name":"City","value":"Unrelated"}]}),
    );
    assert_eq!(result["ok"], true);
    let result = call(
        root,
        "redact_xlsx",
        json!({"path":"form.xlsx","output":"clean.xlsx","fields":["date_of_birth","record_number"]}),
    );
    assert_eq!(
        result["counts"],
        json!({"date_of_birth":1,"record_number":1}),
        "{result}"
    );
    let text = xml(root, "clean.xlsx");
    for token in ["1986", "72612"] {
        assert!(!text.contains(token));
    }
    for token in ["DOB", "MRN", "City", "Unrelated"] {
        assert!(text.contains(token));
    }
}

#[test]
fn blank_external_pdf_can_gain_a_widget_and_refuses_calculated_forms() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let mut doc = Document::with_version("1.7");
    let pages = doc.new_object_id();
    let first = doc.add_object(dictionary! {"Type"=>"Page","Parent"=>pages});
    let second = doc.add_object(dictionary! {"Type"=>"Page","Parent"=>pages});
    doc.set_object(
        pages,
        dictionary! {"Type"=>"Pages","Kids"=>vec![first.into(),second.into()],"Count"=>2,
        "MediaBox"=>vec![0.into(),0.into(),400.into(),500.into()]},
    );
    let catalog = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>pages});
    doc.trailer.set("Root", catalog);
    doc.save(root.join("empty.pdf")).unwrap();
    let result = edit(
        root,
        "empty.pdf",
        "form.pdf",
        json!([{"action":"add","page":2,"x":120,"y":40,"target":"Name","value":"Test"}]),
    );
    assert_eq!(result["ok"], true, "{result}");
    let mut doc = Document::load(root.join("form.pdf")).unwrap();
    let pages = doc.get_pages();
    assert!(!doc.get_dictionary(pages[&1]).unwrap().has(b"Annots"));
    assert_eq!(
        doc.get_dictionary(pages[&2])
            .unwrap()
            .get(b"Annots")
            .unwrap()
            .as_array()
            .unwrap()
            .len(),
        1
    );
    doc.catalog_mut()
        .unwrap()
        .get_mut(b"AcroForm")
        .unwrap()
        .as_dict_mut()
        .unwrap()
        .set("CO", Object::Array(vec![]));
    doc.save(root.join("calculated.pdf")).unwrap();
    let result = edit(
        root,
        "calculated.pdf",
        "bad.pdf",
        json!([{"action":"clear","target":"Name"}]),
    );
    assert_eq!(result["ok"], false);
    assert!(!root.join("bad.pdf").exists());
}

/// `contracts/cases/document.json`, which the Python tools are held to as well.
#[test]
fn nothing_that_was_taken_out_is_left_anywhere_in_the_file() {
    let cases: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/document.json")).unwrap();
    let tag = regex::Regex::new("<[^>]*>").unwrap();
    let mut wrong = vec![];
    for case in cases["documents"].as_array().unwrap() {
        let dir = tempdir().unwrap();
        let root = dir.path();
        let name = case["name"].as_str().unwrap();
        let ext = name.split(' ').next().unwrap();
        let parts: Vec<_> = case["parts"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(part, text)| {
                let text = text.as_str().unwrap().replace("{w}", W).replace("{x}", X);
                (part.as_str(), text.replace("{r}", REL))
            })
            .collect();
        let parts: Vec<_> = parts.iter().map(|(n, t)| (*n, t.as_str())).collect();
        doc(root, &format!("in.{ext}"), &parts);
        let mut args = json!({"path": format!("in.{ext}"), "output": format!("out.{ext}")});
        let tool = if case["fields"].is_array() {
            args["fields"] = case["fields"].clone();
            format!("redact_{ext}")
        } else {
            args["changes"] = case["changes"].clone();
            "edit_document".into()
        };
        let result = call(root, &tool, args);
        let refused = case["refused"] == true;
        if result["ok"] == refused {
            wrong.push(format!("{name}: {result}"));
        }
        if result["ok"] != true || refused {
            continue;
        }
        let text = xml(root, &format!("out.{ext}"));
        let bare = tag.replace_all(&text, "");
        for (key, there) in [("gone", false), ("kept", true)] {
            for value in case[key].as_array().into_iter().flatten() {
                let value = value.as_str().unwrap();
                if (text.contains(value) || bare.contains(value)) != there {
                    wrong.push(format!("{name}: {value} is not {key}"));
                }
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

/// Another program holds a folder for a moment while it changes a file there, and so does a program
/// that this one just starts.
#[cfg(unix)]
#[test]
fn a_folder_another_program_holds_for_a_moment_is_waited_for() {
    let dir = tempdir().unwrap();
    let held = fs::File::open(dir.path()).unwrap();
    held.lock().unwrap();
    let let_go = std::thread::spawn(move || {
        std::thread::sleep(std::time::Duration::from_millis(150));
        drop(held);
    });
    created(dir.path(), "form.docx");
    let_go.join().unwrap();
}

/// One page that says "The secret is Bluebird", with more objects and keys.
fn page(
    root: &Path,
    text: &str,
    objects: &[(u32, Object)],
    on_page: &[(&str, u32)],
    top: &[(&str, u32)],
) {
    let mut doc = Document::with_version("1.7");
    let mut page = dictionary! {"Type"=>"Page","Parent"=>(2, 0),"Contents"=>(4, 0),
    "MediaBox"=>vec![0.into(),0.into(),612.into(),792.into()],
    "Resources"=>dictionary!{"Font"=>dictionary!{"F"=>dictionary!{
        "Type"=>"Font","Subtype"=>"Type1","BaseFont"=>"Helvetica","Encoding"=>"WinAnsiEncoding"}}}};
    if objects
        .first()
        .is_some_and(|(_, one)| one.as_dict().is_ok_and(|d| d.has(b"DescendantFonts")))
    {
        let resources = page.get_mut(b"Resources").unwrap().as_dict_mut().unwrap();
        let fonts = resources.get_mut(b"Font").unwrap().as_dict_mut().unwrap();
        fonts.set("G", (50, 0));
    }
    let mut catalog = dictionary! {"Type"=>"Catalog","Pages"=>(2, 0)};
    for (dict, more) in [(&mut page, on_page), (&mut catalog, top)] {
        for (key, id) in more {
            let array = matches!(*key, "Annots" | "AF");
            let to = Object::Reference((*id, 0));
            dict.set(*key, if array { vec![to].into() } else { to });
        }
    }
    let all = [
        (1, catalog.into()),
        (
            2,
            dictionary! {"Type"=>"Pages","Kids"=>vec![(3, 0).into()],"Count"=>1}.into(),
        ),
        (3, page.into()),
        (
            4,
            Stream::new(dictionary! {}, text.as_bytes().to_vec()).into(),
        ),
    ];
    for (id, object) in all.iter().chain(objects) {
        doc.set_object((*id, 0), object.clone());
    }
    doc.max_id = 99;
    doc.trailer.set("Root", (1, 0));
    doc.save(root.join("in.pdf")).unwrap();
}

/// All strings and streams of a file, unpacked.
fn everything(root: &Path, path: &str) -> String {
    let mut doc = Document::load(root.join(path)).unwrap();
    doc.decompress();
    let mut out = vec![];
    for object in doc.objects.values() {
        out.extend(format!("{object:?}").into_bytes());
        if let Object::Stream(stream) = object {
            out.extend(&stream.content);
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

const SECRET: &str = "BT /F 12 Tf 54 700 Td (The secret is Bluebird) Tj ET";

#[test]
fn a_phrase_is_taken_out_of_what_a_pdf_says_beside_its_pages() {
    let said = |key: &str| Object::from(dictionary! {key => Object::string_literal("a Bluebird")});
    let stream = |kind: &str| {
        Object::from(Stream::new(
            dictionary! {"Type"=>kind},
            b"Bluebird".to_vec(),
        ))
    };
    let note = dictionary! {"Type"=>"Annot","Subtype"=>"Text","Contents"=>text_string("Größe Bluebird"),
    "Rect"=>vec![9.into(),9.into(),20.into(),20.into()]};
    let outline = dictionary! {"First"=>(51, 0),"Last"=>(51, 0),"Count"=>1};
    type On<'a> = &'a [(&'a str, u32)];
    type Case<'a> = (&'a str, &'a str, Vec<Object>, On<'a>, On<'a>, bool);
    let cases: [Case; 9] = [
        (
            "outline",
            SECRET,
            vec![outline.into(), said("Title")],
            &[],
            &[("Outlines", 50)],
            true,
        ),
        (
            "note",
            SECRET,
            vec![note.into()],
            &[("Annots", 50)],
            &[],
            true,
        ),
        (
            "structure",
            SECRET,
            vec![said("Alt")],
            &[],
            &[("StructTreeRoot", 50)],
            true,
        ),
        (
            "page metadata",
            SECRET,
            vec![stream("Metadata")],
            &[("Metadata", 50)],
            &[],
            true,
        ),
        (
            "program data",
            SECRET,
            vec![said("Private")],
            &[("PieceInfo", 50)],
            &[],
            true,
        ),
        (
            "reader text",
            &format!("/Span <</ActualText (Bluebird)>> BDC {SECRET} EMC"),
            vec![],
            &[],
            &[],
            true,
        ),
        (
            "attached file",
            SECRET,
            vec![stream("EmbeddedFile")],
            &[],
            &[("AF", 50)],
            false,
        ),
        (
            "drawn in pieces",
            &format!("{SECRET} BT /F 9 Tf 9 9 Td [(Blue) -10 (bird)] TJ ET"),
            vec![],
            &[],
            &[],
            false,
        ),
        (
            "next line",
            &format!("{SECRET} BT /F 9 Tf 9 TL 9 9 Td (Blue) Tj (bird) ' ET"),
            vec![],
            &[],
            &[],
            false,
        ),
    ];
    for (name, text, objects, on_page, top, ok) in cases {
        let dir = tempdir().unwrap();
        let root = dir.path();
        let objects: Vec<_> = (50..).zip(objects).collect();
        page(root, text, &objects, on_page, top);
        let redacted = json!([{"action":"redact","target":"Bluebird"}]);
        let result = edit(root, "in.pdf", "out.pdf", redacted);
        assert_eq!(result["ok"], ok, "{name}: {result}");
        if ok {
            let left = everything(root, "out.pdf");
            assert!(!left.contains("Bluebird"), "{name}: {left}");
        }
    }
}

#[test]
fn a_field_shows_its_value_as_its_kind_says() {
    let field = |flags: i64, longest: i64| {
        let rect = vec![100.into(), 100.into(), 200.into(), 160.into()];
        let mut field = dictionary! {"Type"=>"Annot","Subtype"=>"Widget","FT"=>"Tx",
        "T"=>text_string("Name"),"Rect"=>rect,"Ff"=>flags};
        if longest > 0 {
            field.set("MaxLen", longest);
        }
        [
            (50, field.into()),
            (51, dictionary! {"Fields"=>vec![(50, 0).into()]}.into()),
        ]
    };
    let long = "one two three four five six seven";
    let cases = [
        (0, 0, "two\nlines", Some(vec!["two lines"])),
        (
            1 << 12,
            0,
            long,
            Some(vec!["one two three four", "five six seven"]),
        ),
        (1 << 13, 0, "hidden", Some(vec!["******"])),
        (1 << 24, 4, "abc", Some(vec!["a", "b", "c"])),
        (0, 4, "abcde", None),
    ];
    for (flags, longest, value, shown) in cases {
        let dir = tempdir().unwrap();
        let root = dir.path();
        page(
            root,
            SECRET,
            &field(flags, longest),
            &[("Annots", 50)],
            &[("AcroForm", 51)],
        );
        let change = json!([{"action":"set","target":"Name","value":value}]);
        let result = edit(root, "in.pdf", "out.pdf", change);
        assert_eq!(result["ok"], shown.is_some(), "{value}: {result}");
        let Some(shown) = shown else { continue };
        let doc = Document::load(root.join("out.pdf")).unwrap();
        let form = doc.objects.values().filter_map(|o| o.as_stream().ok());
        let form = form.into_iter().find(|s| s.dict.has(b"BBox")).unwrap();
        let drawn = lopdf::content::Content::decode(&form.decompressed_content().unwrap()).unwrap();
        let lines = drawn.operations.iter().filter(|op| op.operator == "Tj");
        let lines: Vec<_> = lines
            .map(|op| String::from_utf8_lossy(op.operands[0].as_str().unwrap()))
            .collect();
        assert_eq!(lines, shown);
    }
}

#[test]
#[cfg(unix)]
fn a_name_may_hold_a_colon() {
    let dir = tempdir().unwrap();
    created(dir.path(), "Notes: May.docx");
    assert!(dir.path().join("Notes: May.docx").is_file());
}

#[test]
fn a_page_with_too_many_operations_is_refused() {
    let dir = tempdir().unwrap();
    let redacted = json!([{"action":"redact","target":"Bluebird"}]);
    for (many, ok) in [(1000, true), (1_500_000, false)] {
        let out = format!("out{many}.pdf");
        page(
            dir.path(),
            &format!("{} {SECRET}", "n\n0 g\n".repeat(many)),
            &[],
            &[],
            &[],
        );
        let result = edit(dir.path(), "in.pdf", &out, redacted.clone());
        assert_eq!(result["ok"], ok, "{many}");
    }
}
