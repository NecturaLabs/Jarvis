//! What a prompt holds: the user's words, and pictures.

use base64::{
    Engine as _,
    alphabet::STANDARD,
    engine::{DecodePaddingMode, GeneralPurpose, GeneralPurposeConfig},
};
use jarvis_contracts::Json;
use jarvis_program::raw::Raw;
use jarvis_settings::words::strip;

use crate::{
    Agents, EDITOR, Picture,
    said::{ACP, LIMITS, REFUSED, SAID, say},
};

const LONGEST: usize = EDITOR.at("prompt_characters").whole();
const PICTURES: usize = LIMITS.at("pictures").whole();
const LARGEST: usize = LIMITS.at("picture_bytes").whole();
/// The largest picture's characters.
const LONGEST_DATA: usize = LARGEST * 4 / 3 + 4;
const TYPES: [(&str, &str); 4] = ACP.at("picture_types").pairs();
const CLEAR: &str = "/clear";
/// As `binascii` decodes in its strict mode, which does not mind the bits after the last byte.
const BASE64: GeneralPurpose = GeneralPurpose::new(
    &STANDARD,
    GeneralPurposeConfig::new()
        .with_decode_allow_trailing_bits(true)
        .with_decode_padding_mode(DecodePaddingMode::RequireCanonical),
);

pub enum Block {
    Words(String),
    Picture {
        mime: Option<String>,
        data: Option<String>,
    },
    /// One that Jarvis does not read, by its name.
    Other(String),
}

impl Block {
    fn read(block: Raw<'_>) -> Self {
        let [kind, text, mime, data] = block.get(["type", "text", "mimeType", "data"]);
        let words = |value: Option<Raw<'_>>| value.and_then(Raw::words);
        match words(kind).as_deref() {
            Some("text") => Self::Words(text.map(shown).unwrap_or_default()),
            Some("image") => Self::Picture {
                mime: words(mime),
                data: words(data),
            },
            _ => Self::Other(kind.map_or_else(|| "None".into(), shown)),
        }
    }
}

/// A value as Python puts it into a sentence.
pub fn shown(value: Raw<'_>) -> String {
    value.words().unwrap_or_else(|| value.text())
}

/// The blocks of a prompt, or `None` when it is no list.
pub fn read(prompt: Option<Raw<'_>>) -> Option<Vec<Block>> {
    let prompt = prompt.filter(|prompt| prompt.is_list())?;
    let blocks = prompt.items().into_iter().filter(|block| block.is_object());
    Some(blocks.map(Block::read).collect())
}

/// The words of a prompt, with a line break between two blocks.
pub fn words(blocks: &[Block]) -> String {
    let words = blocks.iter().filter_map(|block| match block {
        Block::Words(words) => Some(words.as_str()),
        _ => None,
    });
    words.collect::<Vec<_>>().join("\n")
}

/// Whether it is words and nothing else.
pub fn is_words_alone(blocks: &[Block]) -> bool {
    let mut each = blocks.iter();
    !blocks.is_empty() && each.all(|block| matches!(block, Block::Words(_)))
}

/// Whether it is the command to start afresh.
pub fn is_clear(blocks: &[Block]) -> bool {
    matches!(blocks, [Block::Words(words)] if strip(words).eq_ignore_ascii_case(CLEAR))
}

/// What a prompt asks and its pictures, or why it is not answered.
pub fn checked(blocks: &[Block], agents: &dyn Agents) -> Result<(String, Vec<Picture>), String> {
    let mut pictures = Vec::new();
    for block in blocks {
        match block {
            Block::Words(_) => {}
            Block::Picture { .. } if pictures.len() == PICTURES => {
                return Err(most("pictures", PICTURES));
            }
            Block::Picture { mime, data } => {
                let number = pictures.len() + 1;
                pictures.push(picture(mime.as_deref(), data.as_deref(), number, agents)?);
            }
            Block::Other(kind) => return Err(say(REFUSED.at("block"), &[("kind", kind)])),
        }
    }
    let words = words(blocks);
    let words = strip(&words);
    if words.len() > LONGEST && words.chars().count() > LONGEST {
        return Err(most("too_long", LONGEST));
    }
    if !words.is_empty() {
        return Ok((words.to_owned(), pictures));
    }
    if pictures.is_empty() {
        return Err(REFUSED.at("empty").words().into());
    }
    Ok((SAID.at("no_words").words().into(), pictures))
}

fn picture(
    mime: Option<&str>,
    data: Option<&str>,
    number: usize,
    agents: &dyn Agents,
) -> Result<Picture, String> {
    let refused = |words: Json| words.words().to_owned();
    let of_type = |mime: &str| {
        let mut types = TYPES.iter();
        types.find(|(name, _)| name.eq_ignore_ascii_case(mime))
    };
    let Some((_, end)) = mime.and_then(of_type) else {
        return Err(refused(REFUSED.at("picture_type")));
    };
    let data = data.ok_or_else(|| refused(REFUSED.at("picture_missing")))?;
    if data.len() > LONGEST_DATA && data.chars().count() > LONGEST_DATA {
        return Err(most("picture_size", LARGEST >> 20));
    }
    let bytes = BASE64
        .decode(data)
        .map_err(|_| refused(REFUSED.at("picture_data")))?;
    let name = format!("picture-{number}");
    agents
        .picture(bytes, &format!("{name}{end}"))
        .map_err(|why| {
            if why.is_empty() {
                say(REFUSED.at("picture_unread"), &[("name", &name)])
            } else {
                why
            }
        })
}

/// A refusal that names a limit, written as `f"{limit:,}"`.
fn most(refused: &str, limit: usize) -> String {
    let digits = limit.to_string();
    let mut written = String::new();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            written.push(',');
        }
        written.push(digit);
    }
    say(REFUSED.at(refused), &[("most", &written)])
}
