use std::io::Write as _;

use flate2::{Compression, write::GzEncoder};
use zip::{ZipWriter, write::SimpleFileOptions};

use super::*;

const ELF: &[u8] = b"\x7fELF\x02\x01\x01\0\0\0\0\0\0\0\0\0";

fn exe() -> Vec<u8> {
    let mut exe = vec![0; 256];
    exe[..2].copy_from_slice(b"MZ");
    exe[0x3c] = 0x80;
    exe[0x80..0x84].copy_from_slice(b"PE\0\0");
    exe
}

fn zipped(files: &[(&str, &[u8])]) -> Vec<u8> {
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    for (name, bytes) in files {
        zip.start_file(*name, SimpleFileOptions::default()).unwrap();
        zip.write_all(bytes).unwrap();
    }
    zip.finish().unwrap().into_inner()
}

fn taped(files: &[(&str, &[u8])]) -> Vec<u8> {
    let mut tape = tar::Builder::new(Vec::new());
    for (name, bytes) in files {
        let mut header = tar::Header::new_gnu();
        header.set_size(bytes.len() as u64);
        header.set_mode(0o755);
        tape.append_data(&mut header, name, *bytes).unwrap();
    }
    tape.into_inner().unwrap()
}

fn packed(bytes: &[u8]) -> Vec<u8> {
    let mut gzip = GzEncoder::new(Vec::new(), Compression::default());
    gzip.write_all(bytes).unwrap();
    gzip.finish().unwrap()
}

fn compound(holds: &[u8]) -> Vec<u8> {
    [magic::OLE, &[0; 3000], holds, &[0; 3000]].concat()
}

fn wide(words: &str) -> Vec<u8> {
    words.encode_utf16().flat_map(u16::to_le_bytes).collect()
}

fn names_in(zip: &[u8]) -> Vec<String> {
    let zip = zip::ZipArchive::new(Cursor::new(zip)).unwrap();
    zip.file_names()
        .map(|name| name.unwrap().into_owned())
        .collect()
}

#[test]
fn programs_do_not_pass_whatever_they_are_called() {
    let mut disc = vec![0; 0x9000];
    disc[0x8001..0x8006].copy_from_slice(b"CD001");
    let mut mac_disk = vec![1; 2000];
    mac_disk.extend([b"koly".as_slice(), &[0; 508]].concat());
    let msi = compound(b"\x84\x10\x0c\0\0\0\0\0\xc0\0\0\0\0\0\0\x46");
    let app = [("Payload/a.app/a", b"x".as_slice())];
    let android = [
        ("AndroidManifest.xml", b"x".as_slice()),
        ("classes.dex", b"x"),
    ];
    for (bytes, is) in [
        (exe(), Refusal::Program("windows")),
        (ELF.to_vec(), Refusal::Program("linux")),
        (
            b"\xcf\xfa\xed\xfe\x07\0\0\x01".to_vec(),
            Refusal::Program("mac"),
        ),
        (
            b"\xca\xfe\xba\xbe\0\0\0\x02".to_vec(),
            Refusal::Program("mac"),
        ),
        (
            b"L\0\0\0\x01\x14\x02\0\0\0".to_vec(),
            Refusal::Program("shortcut"),
        ),
        (
            b"!<arch>\ndebian-binary   1".to_vec(),
            Refusal::Program("package"),
        ),
        (msi, Refusal::Program("package")),
        (mac_disk, Refusal::Program("disk_mac")),
        (zipped(&app), Refusal::Program("ios")),
        (zipped(&android), Refusal::Program("android")),
        (
            zipped(&[("AppxManifest.xml", b"x")]),
            Refusal::Program("package"),
        ),
        (disc, Refusal::Shut("disk")),
        (b"7z\xbc\xaf\x27\x1c\0\x04".to_vec(), Refusal::Shut("seven")),
        (b"Rar!\x1a\x07\x01\0".to_vec(), Refusal::Shut("rar")),
        (b"BZh91AY&SY\0".to_vec(), Refusal::Shut("packed")),
        (packed(ELF), Refusal::Program("linux")),
        (compound(&wide("_VBA_PROJECT")), Refusal::Macros),
        (compound(&wide("EncryptedPackage")), Refusal::Locked),
        (zipped(&[("word/vbaProject.bin", b"x")]), Refusal::Macros),
        (b"PK\x03\x04 and no more".to_vec(), Refusal::Damaged),
    ] {
        for name in ["photo.png", "notes.txt"] {
            let said = keep(name, &bytes);
            assert_eq!(said.as_ref().err(), Some(&is), "{:?}", &bytes[..8]);
            assert_eq!(look(name, &mut Cursor::new(&bytes)).unwrap_err(), is);
            assert!(!is.words(name).contains('{'), "{}", is.words(name));
        }
    }
    let old = keep("GAME.COM", b"\xb4\x09\xba\0\x01\xcd\x21");
    assert_eq!(old, Err(Refusal::Program("windows")));
}

#[test]
fn what_is_no_program_passes_as_it_is() {
    let page = "<title>example.com</title>".as_bytes();
    let class = b"\xca\xfe\xba\xbe\0\0\0\x41\0\x10";
    let jar = zipped(&[
        ("META-INF/MANIFEST.MF", b"Main-Class: A"),
        ("A.class", class),
    ]);
    let document = zipped(&[
        ("[Content_Types].xml", b"<Types/>"),
        ("word/document.xml", b"<w/>"),
    ]);
    let project = taped(&[
        ("a/run.sh", b"#!/bin/sh\nrm -r build"),
        ("a/setup.bat", b"@echo off"),
    ]);
    for (name, bytes) in [
        ("example.com", page),
        ("notes.txt", b"MZ is how a program begins."),
        ("notes.txt", "BZh, wrote he. שלום".as_bytes()),
        ("empty.bin", b""),
        ("run.ps1", b"Remove-Item x"),
        ("A.class", class),
        ("a.wasm", b"\0asm\x01\0\0\0"),
        ("photo.png", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"),
        ("a.jar", &jar),
        ("a.docx", &document),
        ("a.doc", &compound(&wide("WordDocument"))),
        ("a.tar", &project),
        ("a.tar.gz", &packed(&project)),
        ("numbers.csv.gz", &packed(b"a,b\n1,2\n")),
    ] {
        assert_eq!(keep(name, bytes), Ok(Kept::default()), "{name}");
        assert_eq!(look(name, &mut Cursor::new(bytes)), Ok(()), "{name}");
    }
}

#[test]
fn an_archive_loses_the_programs_in_it_and_keeps_the_rest() {
    let exe = exe();
    let inner = zipped(&[("tool", ELF)]);
    let deeper = zipped(&[("one.zip", &zipped(&[("a.txt", b"a")]))]);
    let long = format!("a/{}/tool", "folder".repeat(30));
    let files: [(&str, &[u8]); 7] = [
        ("a/main.py", b"print(1)"),
        ("a/setup.png", &exe),
        ("a/inner.zip", &inner),
        ("a/fine.zip", &zipped(&[("b.txt", b"b")])),
        ("a/deeper.zip", &deeper),
        (&long, ELF),
        ("a/last.txt", b"the end"),
    ];
    let out = ["a/setup.png", "a/inner.zip", "a/deeper.zip", &long];
    let left = ["a/main.py", "a/fine.zip", "a/last.txt"];

    let kept = keep("a.zip", &zipped(&files)).unwrap();
    assert_eq!(kept.left_out, out);
    let anew = kept.anew.unwrap();
    assert_eq!(names_in(&anew), left);
    assert_eq!(keep("a.zip", &anew), Ok(Kept::default()));

    let tape = taped(&files);
    for (name, bytes) in [("a.tar", tape.clone()), ("a.tgz", packed(&tape))] {
        let kept = keep(name, &bytes).unwrap();
        assert_eq!(kept.left_out, out, "{name}");
        let anew = kept.anew.unwrap();
        assert_eq!(keep(name, &anew), Ok(Kept::default()), "{name}");
        let mut all = tar::Archive::new(match name {
            "a.tar" => Box::new(Cursor::new(anew)) as Box<dyn Read>,
            _ => Box::new(flate2::read::GzDecoder::new(Cursor::new(anew))),
        });
        let read = all.entries().unwrap().map(|entry| {
            let mut entry = entry.unwrap();
            let mut words = Vec::new();
            entry.read_to_end(&mut words).unwrap();
            (entry.path().unwrap().display().to_string(), words)
        });
        let read: Vec<_> = read.collect();
        assert_eq!(read.iter().map(|(name, _)| name).collect::<Vec<_>>(), left);
        assert_eq!(read[2].1, b"the end");
        assert_eq!(
            look(name, &mut Cursor::new(&bytes)),
            Err(Refusal::Holds(out.map(str::to_owned).to_vec()))
        );
    }
}

#[test]
fn an_archive_that_cannot_lose_its_programs_does_not_pass() {
    let picture = [
        b"\x89PNG\r\n\x1a\n".as_slice(),
        &[0; 99],
        &zipped(&[("a", ELF)]),
    ]
    .concat();
    let document = zipped(&[("[Content_Types].xml", b"<Types/>"), ("word/a.bin", ELF)]);
    for bytes in [picture, document] {
        assert!(matches!(keep("a.png", &bytes), Err(Refusal::Holds(_))));
    }
    let mut locked = zipped(&[("a.txt", b"a")]);
    let at = locked
        .windows(4)
        .position(|part| part == b"PK\x01\x02")
        .unwrap();
    locked[at + 8] |= 1;
    assert_eq!(keep("a.zip", &locked), Err(Refusal::Locked));
}

#[test]
fn a_bomb_costs_nothing() {
    let zeros = vec![0; 60 << 20];
    let bomb = zipped(&[("a", &zeros), ("b.zip", &zipped(&[("c", &zeros)]))]);
    let began = Instant::now();
    assert_eq!(keep("a.zip", &bomb), Ok(Kept::default()));
    assert!(began.elapsed() < Duration::from_secs(2));
    let ended = archive::seen("a", Is::Zip, &mut Cursor::new(bomb), 0, Instant::now());
    assert_eq!(ended.unwrap_err(), Refusal::TooMuch);
}

#[test]
fn a_glance_unpacks_nothing_and_lets_no_archive_by() {
    assert_eq!(glance("a.png", b"\x89PNG\r\n\x1a\n"), Ok(()));
    assert_eq!(glance("a.png", ELF), Err(Refusal::Program("linux")));
    let zip = zipped(&[("a.txt", b"a")]);
    assert_eq!(glance("a.png", &zip), Err(Refusal::Shut("archive")));
}

#[test]
fn a_sentence_has_few_names_and_no_long_one() {
    let names: Vec<_> = (0..7).map(|at| format!("{at}.exe")).collect();
    assert_eq!(listed(&names), "0.exe, 1.exe, 2.exe, 3.exe, 4.exe, 2 more");
    assert_eq!(told(&"a".repeat(100)).chars().count(), LONGEST_TOLD + 1);
    assert_eq!(told("a\u{7}b\n"), "ab");
}

#[test]
fn a_program_that_a_zip_calls_a_link_does_not_pass() {
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    zip.start_file("notes.txt", SimpleFileOptions::default())
        .unwrap();
    zip.write_all(b"At noon.").unwrap();
    let link = SimpleFileOptions::default();
    zip.add_symlink("python", "/usr/bin/python3", link).unwrap();
    zip.add_symlink("tool", String::from_utf8_lossy(ELF), link)
        .unwrap();
    let zip = zip.finish().unwrap().into_inner();
    let kept = keep("a.zip", &zip).unwrap();
    assert_eq!(kept.left_out, ["tool"]);
    assert_eq!(names_in(&kept.anew.unwrap()), ["notes.txt", "python"]);
}
