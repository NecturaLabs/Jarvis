//! What a text file holds. UTF-8 and UTF-16 with its mark are read, nothing is guessed from a name.

/// How much of a file is looked at to tell text from other data, which has a zero byte early.
pub const LOOKED_AT: usize = 8192;
const UTF_32: [[u8; 4]; 2] = [[0xff, 0xfe, 0, 0], [0, 0, 0xfe, 0xff]];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Encoding {
    Utf8,
    Utf16Little,
    Utf16Big,
}

impl Encoding {
    /// Which one a file is in, or nothing when it is no text that can be read.
    pub fn of(data: &[u8]) -> Option<Self> {
        if UTF_32.iter().any(|mark| data.starts_with(mark)) {
            None
        } else if data.starts_with(&[0xff, 0xfe]) {
            Some(Self::Utf16Little)
        } else if data.starts_with(&[0xfe, 0xff]) {
            Some(Self::Utf16Big)
        } else {
            (!has_zero(data)).then_some(Self::Utf8)
        }
    }

    /// The whole text of `data`, which has no mark any more. Nothing when some of it is no character.
    pub fn read(self, data: &[u8]) -> Option<String> {
        let unit = match self {
            Self::Utf8 => return String::from_utf8(data.to_vec()).ok(),
            Self::Utf16Little => u16::from_le_bytes,
            Self::Utf16Big => u16::from_be_bytes,
        };
        let (pairs, rest) = data.as_chunks::<2>();
        let units: Vec<_> = pairs.iter().map(|pair| unit(*pair)).collect();
        String::from_utf16(&units).ok().filter(|_| rest.is_empty())
    }

    /// The bytes for `text`, without a mark.
    pub fn written(self, text: &str) -> Vec<u8> {
        match self {
            Self::Utf8 => text.as_bytes().to_vec(),
            Self::Utf16Little => text.encode_utf16().flat_map(u16::to_le_bytes).collect(),
            Self::Utf16Big => text.encode_utf16().flat_map(u16::to_be_bytes).collect(),
        }
    }
}

/// Whether a file is other data than text in UTF-8.
pub fn has_zero(data: &[u8]) -> bool {
    data.iter().take(LOOKED_AT).any(|byte| *byte == 0)
}

/// The text of a file, or of its start when it is not the `whole` one: what is cut off there is no
/// mistake. In UTF-8 what is no character is marked as such, in UTF-16 it means that this is no text.
pub fn preview(data: &[u8], whole: bool) -> Option<String> {
    let encoding = Encoding::of(data)?;
    if encoding == Encoding::Utf8 {
        let data = data.strip_prefix(b"\xef\xbb\xbf").unwrap_or(data);
        return Some(String::from_utf8_lossy(data).into_owned());
    }
    let (pairs, rest) = data[2..].as_chunks::<2>();
    let units = pairs.iter().map(|pair| match encoding {
        Encoding::Utf16Big => u16::from_be_bytes(*pair),
        _ => u16::from_le_bytes(*pair),
    });
    let mut units: Vec<u16> = units.collect();
    if !whole
        && units
            .last()
            .is_some_and(|last| (0xd800..0xdc00).contains(last))
    {
        units.pop();
    }
    let text = String::from_utf16(&units).ok()?;
    (!text.contains('\0') && (rest.is_empty() || !whole)).then_some(text)
}

/// `str.splitlines(keepends=True)`.
pub fn lines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut from = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((at, c)) = chars.next() {
        if !is_end(c) {
            continue;
        }
        let pair = c == '\r' && chars.next_if(|(_, next)| *next == '\n').is_some();
        let to = at + c.len_utf8() + usize::from(pair);
        lines.push(&text[from..to]);
        from = to;
    }
    if from < text.len() {
        lines.push(&text[from..]);
    }
    lines
}

fn is_end(c: char) -> bool {
    matches!(c, '\n'..='\r' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}')
}

/// One such line without its end.
pub fn without_end(line: &str) -> &str {
    let line = line.strip_suffix("\r\n").unwrap_or(line);
    line.strip_suffix(is_end).unwrap_or(line)
}

/// Whether the start of a file is no UTF-8. A character cut off at its end is none only in a `whole`
/// file.
pub fn has_broken_start(data: &[u8], whole: bool) -> bool {
    std::str::from_utf8(data).is_err_and(|error| whole || error.error_len().is_some())
}
