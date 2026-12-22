use crate::{
    Media,
    files::{self, Snapshot},
    prepare,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use image::{DynamicImage, ImageFormat};
use serde_json::json;
use std::{fs, io::Cursor, sync::atomic::AtomicBool};

pub static ACTIVE: AtomicBool = AtomicBool::new(false);

pub fn project() -> tempfile::TempDir {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path().join("dist");
    fs::create_dir_all(root.join("assets")).unwrap();
    fs::write(root.join("index.html"), "<h1>Demo</h1>").unwrap();
    fs::write(root.join("assets/page.css"), "h1{color:navy}").unwrap();
    temp
}

pub fn png() -> Vec<u8> {
    let mut out = Cursor::new(Vec::new());
    DynamicImage::new_rgb8(48, 24)
        .write_to(&mut out, ImageFormat::Png)
        .unwrap();
    out.into_inner()
}

#[cfg(unix)]
pub fn program(dir: &std::path::Path, name: &str, script: &str) -> std::path::PathBuf {
    use std::os::unix::fs::PermissionsExt;
    let exe = dir.join(name);
    fs::write(&exe, format!("#!/bin/sh\nset -eu\n{script}\n")).unwrap();
    fs::set_permissions(&exe, fs::Permissions::from_mode(0o700)).unwrap();
    exe
}

#[test]
fn snapshot_is_private_immutable_and_matches_the_mount() {
    let temp = project();
    let root = temp.path().canonicalize().unwrap();
    let snapshot = Snapshot::new(&root, "./dist/index.html", true, &ACTIVE).unwrap();
    let full = root.join("dist/index.html");
    let same = Snapshot::new(&root, full.to_str().unwrap(), true, &ACTIVE).unwrap();
    assert_eq!(
        (&same.output, &same.digest),
        (&snapshot.output, &snapshot.digest)
    );
    let elsewhere = root.parent().unwrap().join("elsewhere/index.html");
    fs::create_dir_all(root.join("site/.cache")).unwrap();
    fs::write(root.join("site/index.html"), "page").unwrap();
    let refused = Snapshot::new(&root, "site", true, &ACTIVE).err();
    assert!(refused.unwrap().contains("such as dist"));
    let refused = Snapshot::new(&root, elsewhere.to_str().unwrap(), true, &ACTIVE).err();
    assert!(refused.unwrap().contains("in the project"));
    let copy = snapshot.dir.path().join("build");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(snapshot.dir.path())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o700
        );
        assert_eq!(
            fs::metadata(copy.join("index.html"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o400
        );
    }
    fs::write(root.join("dist/index.html"), "new").unwrap();
    let bytes = files::assets(&copy.canonicalize().unwrap(), false, &ACTIVE).unwrap();
    assert_eq!(bytes["index.html"], b"<h1>Demo</h1>");
    assert_eq!(files::manifest(&bytes), snapshot.digest);
    assert_ne!(
        Snapshot::new(&root, "dist", true, &ACTIVE).unwrap().digest,
        snapshot.digest
    );
    drop(snapshot);
    assert!(!copy.exists());
}

#[test]
fn snapshot_refuses_private_files_links_missing_entry_and_bad_paths() {
    let temp = project();
    let root = temp.path().canonicalize().unwrap();
    for path in [
        "",
        "/",
        "../dist",
        "dist/../dist",
        "dist/assets",
        "dist/not-index.html",
        ".hidden",
    ] {
        assert!(
            Snapshot::new(&root, path, false, &ACTIVE).is_err(),
            "{path}"
        );
    }
    for name in [
        "AGENTS.md",
        ".env",
        "guide.instructions.MD",
        "CLAUDE.md ",
        "hidden.json",
    ] {
        let extra = root.join("dist").join(name);
        fs::write(&extra, b"hidden").unwrap();
        assert!(Snapshot::new(&root, "dist", true, &ACTIVE).is_err());
        // The preview opens a project folder as it is and leaves these out of its copy.
        let copy = files::assets(&root.join("dist"), false, &ACTIVE).unwrap();
        assert_eq!(copy.contains_key(name), name == "hidden.json");
        fs::remove_file(extra).unwrap();
    }
    let source = root.join("dist/index.html");
    fs::hard_link(&source, root.join("second")).unwrap();
    assert!(Snapshot::new(&root, "dist", false, &ACTIVE).is_err());
}

#[test]
fn submission_reencodes_pixels_and_rejects_ambiguous_or_unsupported_input() {
    let temp = project();
    // Simulate a pasted drive path on Windows. canonicalize() produces a device path there.
    #[cfg(windows)]
    let path = temp.path().join("private name.PNG");
    #[cfg(unix)]
    let path = temp.path().canonicalize().unwrap().join("private name.PNG");
    let mut bytes = png();
    bytes.extend_from_slice(b"private trailer");
    fs::write(&path, &bytes).unwrap();
    let paste = json!({"mime":"image/png","base64":STANDARD.encode(&bytes)});
    let urls = prepare(&[json!({"path":path}), paste.clone()]).unwrap();
    assert_eq!(urls.len(), 2);
    assert_eq!(urls[0], urls[1]);
    let raw = STANDARD
        .decode(urls[0].strip_prefix("data:image/png;base64,").unwrap())
        .unwrap();
    assert!(!raw.windows(7).any(|w| w == b"private"));
    assert_eq!(image::load_from_memory(&raw).unwrap().width(), 48);
    for invalid in [
        json!({"path":"relative.png"}),
        json!({"path":"//host/image.png"}),
        json!({"path":path,"base64":"AA=="}),
        json!({"mime":"image/svg+xml","base64":"AA=="}),
        json!({"mime":"image/png","base64":"bad!"}),
        json!({"mime":"image/png","base64":"AA=="}),
    ] {
        let error = prepare(&[invalid]).unwrap_err();
        assert!(!error.contains("private"));
    }
    assert!(prepare(&vec![paste; 7]).is_err());
    fs::File::create(&path)
        .unwrap()
        .set_len(files::MAX_IMAGE as u64 + 1)
        .unwrap();
    assert!(prepare(&[json!({"path":path})]).is_err());
}

#[cfg(unix)]
#[test]
fn linked_parents_do_not_expose_media_or_builds() {
    let temp = project();
    let root = temp.path().canonicalize().unwrap();
    fs::write(root.join("dist/item.png"), png()).unwrap();
    std::os::unix::fs::symlink(root.join("dist"), root.join("alias")).unwrap();
    assert!(prepare(&[json!({"path":root.join("alias/item.png")})]).is_err());
    assert!(Snapshot::new(&root, "alias/index.html", false, &ACTIVE).is_err());
    std::os::unix::fs::symlink(root.join("dist/index.html"), root.join("dist/link.html")).unwrap();
    assert!(Snapshot::new(&root, "dist", true, &ACTIVE).is_err());
}

#[test]
fn a_preview_leaves_packages_out() {
    let temp = project();
    let root = temp.path().canonicalize().unwrap();
    let package = root.join("dist/node_modules/tool");
    fs::create_dir_all(&package).unwrap();
    fs::write(package.join("index.js"), "x").unwrap();
    let copy = files::assets(&root.join("dist"), false, &ACTIVE).unwrap();
    assert!(!copy.keys().any(|name| name.contains("node_modules")));
}

#[test]
fn a_folder_that_cannot_be_served_names_the_file_in_the_way() {
    let temp = project();
    let root = temp.path().canonicalize().unwrap();
    for extra in ["js/scratch.txt", "js/.env"] {
        let path = root.join("dist").join(extra);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, "x").unwrap();
        let refusal = files::assets(&root.join("dist"), true, &ACTIVE).unwrap_err();
        assert_eq!(
            files::in_the_way(&root, "dist/index.html", true, refusal),
            Some(format!("dist/{extra}"))
        );
        fs::remove_file(path).unwrap();
    }
    assert_eq!(
        files::in_the_way(&root, "dist", true, "Another reason."),
        None
    );
}

#[test]
fn cancel_and_unknown_operations_never_ask_for_permission() {
    let temp = project();
    let mut media = Media::new(temp.path().into());
    assert!(!media.available("run_command"));
    let result = media.execute(
        "serve_site",
        &json!({"path":"dist"}),
        &AtomicBool::new(true),
        &mut |_| panic!(),
    );
    assert_eq!(result["reason"], "cancelled");
    let result = media.execute("unknown", &json!({}), &ACTIVE, &mut |_| panic!());
    assert_eq!(result["ok"], false);
    media.clear();
}

#[cfg(unix)]
#[test]
fn project_binaries_and_aliases_are_ineligible() {
    let temp = project();
    let root = temp.path().join("dist");
    let binary = program(&root, "agent-browser", "exit 1");
    let alias = temp.path().join("alias");
    std::os::unix::fs::symlink(&binary, &alias).unwrap();
    assert!(crate::process::external(&binary, &root).is_none());
    assert!(crate::process::external(&alias, &root).is_none());
}

#[test]
fn applies_exif_rotation_and_strips_exif_and_private_profiles() {
    use image::{ImageDecoder, ImageEncoder, ImageReader, codecs::jpeg::JpegEncoder};
    let mut raw = Vec::new();
    let mut encoder = JpegEncoder::new(&mut raw);
    encoder
        .set_icc_profile(b"private profile".to_vec())
        .unwrap();
    // Little-endian TIFF with a single orientation tag, 90 degrees clockwise.
    let exif = [
        73, 73, 42, 0, 8, 0, 0, 0, 1, 0, 18, 1, 3, 0, 1, 0, 0, 0, 6, 0, 0, 0, 0, 0, 0, 0,
    ];
    encoder.set_exif_metadata(exif.to_vec()).unwrap();
    encoder
        .encode_image(&DynamicImage::new_rgb8(48, 24))
        .unwrap();
    let urls = prepare(&[json!({"mime":"image/jpeg","base64":STANDARD.encode(raw)})]).unwrap();
    let png = STANDARD
        .decode(urls[0].strip_prefix("data:image/png;base64,").unwrap())
        .unwrap();
    let mut decoder = ImageReader::with_format(Cursor::new(png), ImageFormat::Png)
        .into_decoder()
        .unwrap();
    assert_eq!(decoder.dimensions(), (24, 48));
    assert_eq!(decoder.icc_profile().unwrap(), None);
    assert_eq!(decoder.exif_metadata().unwrap(), None);
}
