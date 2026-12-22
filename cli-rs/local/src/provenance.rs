use crate::Local;
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;
use unicode_normalization::UnicodeNormalization;

static DROPPED: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{M}\p{Cf}\p{Cc}]").unwrap());
static SCHEME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b(?:https?|ftp)://(?:www\.)?|\bwww\.").unwrap());

fn plain(s: &str) -> String {
    let folded: String = s
        .nfkd()
        .map(|c| if c.is_whitespace() { ' ' } else { c })
        .collect();
    let folded = DROPPED
        .replace_all(&folded, "")
        .to_lowercase()
        .replace('ß', "ss")
        .replace('ς', "σ");
    let words = SCHEME
        .replace_all(&folded, " ")
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    format!(" {words} ")
}

fn pieces(target: &str, owner: &str) -> Vec<String> {
    let whole = plain(target);
    let mut parts = vec![whole.clone()];
    if let Some(leaf) = target.rsplit(['\\', '/']).find(|s| !s.trim().is_empty()) {
        parts.push(plain(leaf));
    }
    let words: Vec<_> = whole.split_whitespace().collect();
    parts.extend(words.windows(4).map(|w| format!(" {} ", w.join(" "))));
    let said = plain(owner);
    parts.retain(|part| part.trim().chars().count() >= 4 && !said.contains(part));
    parts
}

pub(crate) struct Evidence {
    origin: &'static str,
    text: String,
    paths: Vec<String>,
    prose: String,
}

impl Local {
    pub(crate) fn remember(&mut self, out: &Value) {
        if !self.editor {
            return;
        }
        let origin = match out["origin"].as_str() {
            Some("file") => "file",
            Some("shell") => "shell",
            _ => return,
        };
        let text = out["text"].as_str().unwrap_or_default().to_owned();
        let paths = out["entries"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|e| e["path"].as_str().map(String::from))
            .collect();
        let prose = out["prose"].as_str().unwrap_or_default().to_owned();
        self.turn.evidence.push(Evidence {
            origin,
            text,
            paths,
            prose,
        });
    }

    pub(crate) fn outside_target(&self, name: &str, args: &Value) -> Option<&'static str> {
        if self.mode.unrestricted() {
            return None;
        }
        let command = name == "run_command";
        if command && self.commands_checked {
            return None;
        }
        let target = args[if command { "command" } else { "path" }].as_str()?;
        let parts = pieces(target, &self.turn.owner);
        if parts.is_empty() {
            return None;
        }
        let matches = |text: &str| {
            let normalized = plain(text);
            parts.iter().any(|part| normalized.contains(part))
        };
        if self.turn.outside.iter().any(|s| matches(s)) {
            return Some("outside");
        }
        for entry in &self.turn.evidence {
            if command && entry.origin == "shell" {
                continue;
            }
            let text = if !command && entry.paths.iter().any(|s| s == target) {
                &entry.prose
            } else {
                &entry.text
            };
            if matches(text) {
                return Some(entry.origin);
            }
        }
        None
    }
}

impl Local {
    pub fn from_outside(&self, value: &str, outside: &[String]) -> bool {
        from_outside(value, &self.turn.owner, outside)
    }
}
/// Whether this value appears in the outside text and not in the user's own words.
pub fn from_outside(value: &str, owner: &str, outside: &[String]) -> bool {
    let parts = pieces(value, owner);
    outside.iter().any(|text| {
        let data = plain(text);
        parts.iter().any(|part| data.contains(part))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn whole_words_leaf_runs_and_user_precedence() {
        assert_eq!(plain("Éxam\u{200b}ple.COM"), " example com ");
        assert!(
            pieces("sub/page.txt", "page.txt")
                .iter()
                .all(|s| s != " page txt ")
        );
        assert!(pieces("one two three four five", "").contains(&" two three four five ".into()));
    }
}
