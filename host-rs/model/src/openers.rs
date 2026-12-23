//! The words a reply opens with out of eagerness, each made a little less likely (`opener_bias` of
//! `jarvis/replyguard.py`).

use std::{fmt, fs, path::Path};

use serde::{
    Deserialize, Deserializer as _,
    de::{IgnoredAny, MapAccess, Visitor},
};
use serde_json::{Map, Value};

use crate::fault::CONTRACT;

/// How a tokenizer that works on bytes writes the space before a word.
const SPACE: char = '\u{120}';

#[derive(Deserialize)]
struct Contract {
    openers: Openers,
}

#[derive(Deserialize)]
struct Openers {
    words: Vec<String>,
    bias: f64,
}

/// What the tokenizer in this folder has for the words, as a request's `logit_bias`. Only a word
/// that is one token, alone or after a space, is in it. Empty when it cannot be read.
pub fn bias(tokenizer: &Path) -> Map<String, Value> {
    let Contract { openers } = serde_json::from_str(CONTRACT).expect("the contract has them");
    let words = openers.words.into_iter();
    let words = words.flat_map(|word| [word.clone(), format!("{SPACE}{word}")]);
    let words: Vec<_> = words.collect();
    let vocabulary = fs::read_to_string(tokenizer.join("vocab.json")).unwrap_or_default();
    let tokens = in_vocabulary(&vocabulary, &words).unwrap_or_default();
    let tokens = tokens.into_iter().filter(|id| id.is_i64() || id.is_u64());
    tokens
        .map(|id| (id.to_string(), openers.bias.into()))
        .collect()
}

/// What an object holds under these names. Nothing else of it is kept: it has some 200,000 more.
fn in_vocabulary(text: &str, words: &[String]) -> serde_json::Result<Vec<Value>> {
    struct Wanted<'a>(&'a [String]);

    impl<'de> Visitor<'de> for Wanted<'_> {
        type Value = Vec<Value>;

        fn expecting(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
            to.write_str("a vocabulary")
        }

        fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Vec<Value>, A::Error> {
            let mut found = vec![Value::Null; self.0.len()];
            while let Some(word) = map.next_key::<String>()? {
                match self.0.iter().position(|wanted| *wanted == word) {
                    Some(at) => found[at] = map.next_value()?,
                    None => drop(map.next_value::<IgnoredAny>()?),
                }
            }
            Ok(found)
        }
    }

    let mut read = serde_json::Deserializer::from_str(text);
    let found = read.deserialize_map(Wanted(words))?;
    read.end()?;
    Ok(found)
}
