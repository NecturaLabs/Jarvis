//! How a text file is stored. UTF-16 is known by its mark and never guessed.
use crate::{Error, Result};

/// A file with a NUL in its first bytes is no text.
const PROBE: usize = 8192;
const UTF8: &[u8] = b"\xef\xbb\xbf";

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub(crate) enum Encoding {
    #[default]
    Utf8,
    /// UTF-8 that begins with a byte order mark.
    Marked,
    Little,
    Big,
    /// Not UTF-8. It can be read, but what it holds could not be written back.
    Unknown,
}

/// The text of a file without its mark, and how to store it again.
pub(crate) fn decode(bytes: &[u8]) -> Result<(String, Encoding)> {
    let units = |rest: &[u8], unit: fn([u8; 2]) -> u16| {
        let (pairs, odd) = rest.as_chunks::<2>();
        let text = String::from_utf16(&pairs.iter().map(|&p| unit(p)).collect::<Vec<_>>());
        text.ok().filter(|_| odd.is_empty())
    };
    let (text, kind) = if let Some(rest) = bytes.strip_prefix(b"\xff\xfe") {
        (units(rest, u16::from_le_bytes), Encoding::Little)
    } else if let Some(rest) = bytes.strip_prefix(b"\xfe\xff") {
        (units(rest, u16::from_be_bytes), Encoding::Big)
    } else {
        let (rest, kind) = bytes
            .strip_prefix(UTF8)
            .map_or((bytes, Encoding::Utf8), |rest| (rest, Encoding::Marked));
        match std::str::from_utf8(rest) {
            Ok(text) => (Some(text.to_owned()), kind),
            Err(_) => (
                Some(String::from_utf8_lossy(rest).into_owned()),
                Encoding::Unknown,
            ),
        }
    };
    text.filter(|text| !text.contains('\0'))
        .map(|text| (text, kind))
        .ok_or_else(|| Error::invalid("Binary files are unsupported."))
}

/// The text of a file for a search, or None: it begins as no text does.
pub(crate) fn readable(bytes: &[u8]) -> Option<String> {
    let wide = [b"\xff\xfe", b"\xfe\xff"]
        .iter()
        .any(|mark| bytes.starts_with(*mark));
    if wide || bytes[..bytes.len().min(PROBE)].contains(&0) {
        return decode(bytes).ok().map(|(text, _)| text);
    }
    let bytes = bytes.strip_prefix(UTF8).unwrap_or(bytes);
    Some(String::from_utf8_lossy(bytes).into_owned())
}

impl Encoding {
    pub fn encode(self, text: &str) -> Vec<u8> {
        match self {
            Self::Utf8 | Self::Unknown => text.into(),
            Self::Marked => [UTF8, text.as_bytes()].concat(),
            Self::Little => ("\u{feff}".encode_utf16())
                .chain(text.encode_utf16())
                .flat_map(u16::to_le_bytes)
                .collect(),
            Self::Big => ("\u{feff}".encode_utf16())
                .chain(text.encode_utf16())
                .flat_map(u16::to_be_bytes)
                .collect(),
        }
    }
}
