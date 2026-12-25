//! What the first and last bytes of a file say that it is. A name only counts where they say nothing.

use std::io::{self, Read, Seek, SeekFrom};

/// How much of the start of a file is looked at. The mark of a tape archive is the last that counts.
pub const HEAD: usize = 4096;
/// Where a disc image names itself.
const DISC: u64 = 0x8001;
/// The end of a disk image of macOS.
const TAIL: u64 = 512;
/// What a compound file has in its directory, whose names have two bytes a letter.
pub const OLE: &[u8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1";
const MACROS: &str = "_VBA_PROJECT";
const LOCKED: &str = "EncryptedPackage";
/// The class of an installer package of Windows.
const MSI: &[u8] = b"\x84\x10\x0c\x00\x00\x00\x00\x00\xc0\x00\x00\x00\x00\x00\x00\x46";
/// A class file of Java begins as a program for several Macs does. There the number of its parts comes
/// next, and here the version of Java, which began with 45.
const FIRST_JAVA: u32 = 45;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Is {
    /// Text, a picture, data, source or anything else that runs nothing by itself.
    Data,
    /// By its name in `contracts/texts.json`.
    Program(&'static str),
    /// An archive that cannot be looked into here, by its name there.
    Shut(&'static str),
    Macros,
    /// With a password.
    Locked,
    Zip,
    Gzip,
    Tar,
}

const BEGINS: [(&[u8], Is); 25] = [
    (b"\x7fELF", Is::Program("linux")),
    (b"\xfe\xed\xfa\xce", Is::Program("mac")),
    (b"\xfe\xed\xfa\xcf", Is::Program("mac")),
    (b"\xce\xfa\xed\xfe", Is::Program("mac")),
    (b"\xcf\xfa\xed\xfe", Is::Program("mac")),
    (b"\xca\xfe\xba\xbf", Is::Program("mac")),
    (b"L\0\0\0\x01\x14\x02\0", Is::Program("shortcut")),
    (b"!<arch>\ndebian-binary", Is::Program("package")),
    (b"\xed\xab\xee\xdb", Is::Program("package")),
    (b"xar!", Is::Program("package")),
    (b"hsqs", Is::Program("package")),
    (b"flatpak\0", Is::Program("package")),
    (b"xdg-app\0", Is::Program("package")),
    (b"7z\xbc\xaf\x27\x1c", Is::Shut("seven")),
    (b"Rar!\x1a\x07", Is::Shut("rar")),
    (b"MSCF\0\0\0\0", Is::Shut("cab")),
    (b"\xfd7zXZ\0", Is::Shut("packed")),
    (b"BZh", Is::Shut("packed")),
    (b"\x28\xb5\x2f\xfd", Is::Shut("packed")),
    (b"\x1f\x9d", Is::Shut("packed")),
    (b"vhdxfile", Is::Shut("disk")),
    (b"KDMV", Is::Shut("disk")),
    (b"QFI\xfb", Is::Shut("disk")),
    (b"PK\x03\x04", Is::Zip),
    (b"\x1f\x8b", Is::Gzip),
];
/// What runs when it is opened, and has no mark of its own.
const PROGRAMS: [&str; 3] = [".com", ".scr", ".pif"];
/// What is a disk inside an archive, where only its start is looked at.
const DISKS: [&str; 6] = [".iso", ".vhd", ".vhdx", ".vmdk", ".dmg", ".qcow2"];

/// What its first bytes say of a file.
pub fn head(name: &str, head: &[u8]) -> Is {
    if head.starts_with(b"MZ") && head.iter().take(64).any(|byte| *byte == 0) {
        return Is::Program("windows"); // a text may begin so, too
    }
    if let Some(rest) = head.strip_prefix(b"\xca\xfe\xba\xbe") {
        let next = rest
            .first_chunk()
            .map_or(0, |next| u32::from_be_bytes(*next));
        return if next < FIRST_JAVA {
            Is::Program("mac")
        } else {
            Is::Data
        };
    }
    if let Some((_, is)) = BEGINS.iter().find(|(begins, _)| head.starts_with(begins)) {
        return match is {
            // "BZh" begins words, too: the size of its blocks comes next, and then a number.
            Is::Shut("packed") if head.starts_with(b"BZh") && !is_bzip(head) => Is::Data,
            is => *is,
        };
    }
    if is_tar(head) {
        return Is::Tar;
    }
    let ends = |names: &[&str]| {
        let name = name.trim_end_matches(['.', ' ']).to_ascii_lowercase();
        names.iter().any(|ending| name.ends_with(ending))
    };
    let is_text = std::str::from_utf8(head).is_ok_and(|text| !text.contains('\0'))
        || head.len() == HEAD && !head.contains(&0); // a letter may be cut
    if !is_text && ends(&PROGRAMS) {
        return Is::Program("windows");
    }
    if !is_text && ends(&DISKS) {
        return Is::Shut("disk");
    }
    Is::Data
}

fn is_bzip(head: &[u8]) -> bool {
    head.get(3).is_some_and(u8::is_ascii_digit)
        && head.get(4..10) == Some(b"\x31\x41\x59\x26\x53\x59")
}

/// Whether a block is the header of a tape archive, by its sum. The oldest ones have no other mark.
fn is_tar(head: &[u8]) -> bool {
    let Some(block) = head.first_chunk::<512>() else {
        return false;
    };
    let told = block[148..156]
        .iter()
        .filter(|byte| (b'0'..=b'7').contains(byte));
    let told = told.fold(0_u32, |sum, byte| {
        sum.wrapping_mul(8) + u32::from(byte - b'0')
    });
    let sum = |range: &[u8]| range.iter().map(|byte| u32::from(*byte)).sum::<u32>();
    block[0] != 0 && told == sum(&block[..148]) + 8 * u32::from(b' ') + sum(&block[156..])
}

/// What a whole file is. One that has an archive behind something else is that archive.
pub fn whole(name: &str, file: &mut (impl Read + Seek)) -> io::Result<Is> {
    let first = start(file)?;
    let is = head(name, &first);
    if is != Is::Data {
        return Ok(is);
    }
    let length = file.seek(SeekFrom::End(0))?;
    if first.starts_with(OLE) {
        return compound(file);
    }
    if at(file, DISC, 5)? == b"CD001" {
        return Ok(Is::Shut("disk"));
    }
    if at(file, length.saturating_sub(TAIL), 4)? == b"koly" {
        return Ok(Is::Program("disk_mac"));
    }
    let most = 22 + u64::from(u16::MAX); // the end of a zip with the longest note
    let end = at(
        file,
        length.saturating_sub(most),
        usize::try_from(most).unwrap_or_default(),
    )?;
    if finds(&end, b"PK\x05\x06") {
        return Ok(Is::Zip);
    }
    Ok(Is::Data)
}

/// The first bytes of a file.
pub fn start(file: &mut (impl Read + Seek)) -> io::Result<Vec<u8>> {
    at(file, 0, HEAD)
}

fn at(file: &mut (impl Read + Seek), from: u64, most: usize) -> io::Result<Vec<u8>> {
    file.seek(SeekFrom::Start(from))?;
    let mut read = Vec::new();
    file.take(most as u64).read_to_end(&mut read)?;
    Ok(read)
}

fn finds(all: &[u8], words: &[u8]) -> bool {
    all.windows(words.len()).any(|part| part == words)
}

/// An old document of Office, an installer or a locked new document.
fn compound(file: &mut (impl Read + Seek)) -> io::Result<Is> {
    let wide = |words: &str| words.encode_utf16().flat_map(u16::to_le_bytes).collect();
    let looked_for: [(Vec<u8>, Is); 3] = [
        (MSI.to_vec(), Is::Program("package")),
        (wide(MACROS), Is::Macros),
        (wide(LOCKED), Is::Locked),
    ];
    let longest = looked_for.iter().map(|(words, _)| words.len()).max();
    let longest = longest.unwrap_or_default();
    file.seek(SeekFrom::Start(0))?;
    let (mut held, mut found) = (Vec::new(), None::<usize>);
    loop {
        let read = file.by_ref().take(1 << 20).read_to_end(&mut held)?;
        let here = looked_for.iter().position(|(words, _)| finds(&held, words));
        found = found.into_iter().chain(here).min(); // the worst counts
        if read == 0 || found == Some(0) {
            return Ok(found.map_or(Is::Data, |at| looked_for[at].1));
        }
        held.drain(..held.len().saturating_sub(longest));
    }
}
