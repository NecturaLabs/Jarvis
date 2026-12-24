//! How a long answer goes on, in lines for the terminal beside its reply.

use std::time::{Duration, Instant};

use jarvis_agent::run::Progress;
use jarvis_program::pyjson::is_printable;

use crate::line::{LINE, filled};

/// The calls that carry the reply, which is printed in the end.
const REPLIES: [&str; 2] = ["reply", "no_action"];

/// Says how a long answer goes on: when the work changes, and now and then meanwhile.
#[derive(Default)]
pub struct Pace {
    doing: String,
    said: Option<Instant>,
}

impl Pace {
    /// The line for this, if one is due.
    pub fn line(&mut self, progress: &Progress) -> Option<String> {
        let still = Duration::from_secs(LINE.progress.still_at_it_s);
        let is_soon = self.said.is_some_and(|said| said.elapsed() < still);
        if self.doing == progress.doing && is_soon {
            return None;
        }
        self.doing.clone_from(&progress.doing);
        self.said = Some(Instant::now());
        let is_reply = REPLIES.contains(&progress.doing.as_str());
        (!is_reply).then(|| told(progress) + "\n")
    }
}

/// One line of printable characters, the last a mark when something was cut.
fn short(words: &str) -> String {
    let printable = |letter| if is_printable(letter) { letter } else { ' ' };
    let words: String = words.chars().map(printable).collect();
    let words = words.split_whitespace().collect::<Vec<_>>().join(" ");
    match words.char_indices().nth(LINE.progress.tool_characters - 1) {
        Some((at, _)) if words[at..].chars().nth(1).is_some() => format!("{}…", &words[..at]),
        _ => words,
    }
}

/// `progress_label` of `activity.py`.
fn told(progress: &Progress) -> String {
    let say = |name: &str, with: &[(&str, &str)]| {
        let words = LINE.progress.said.get(name);
        filled(words.map_or("", String::as_str), with)
    };
    let what = match progress.doing.as_str() {
        "thinking" => say("thinking", &[]),
        call => say("call", &[("what", &short(&call.replace('_', " ")))]),
    };
    let tokens = match progress.tokens {
        few @ 0..1000 => few.to_string(),
        many => format!("{:.1}k", many as f64 / 1000.0),
    };
    let speed = say("speed", &[("rate", &format!("{:.0}", progress.rate))]);
    let is_fast = progress.rate > 0.0;
    let with = [("what", &*what), ("tokens", &tokens), ("speed", &speed)];
    say(if is_fast { "fast" } else { "line" }, &with)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn at(doing: &str, tokens: u64, rate: f64) -> Progress {
        Progress {
            doing: doing.into(),
            tokens,
            rate,
            seconds: 1.0,
            step: 1,
            last: String::new(),
        }
    }

    #[test]
    fn a_line_comes_when_the_work_changes() {
        let mut pace = Pace::default();
        let line = pace.line(&at("thinking", 1240, 66.4));
        assert_eq!(line.unwrap(), "Thinking · about 1.2k tokens · 66 tok/s\n");
        assert_eq!(pace.line(&at("thinking", 1300, 66.4)), None);
        // It still thinks, a while later.
        let still = Duration::from_secs(LINE.progress.still_at_it_s);
        pace.said = Instant::now().checked_sub(still);
        let line = pace.line(&at("thinking", 2300, 66.4));
        assert_eq!(line.unwrap(), "Thinking · about 2.3k tokens · 66 tok/s\n");
        let line = pace.line(&at("write_file", 512, 0.0));
        assert_eq!(line.unwrap(), "Preparing write file · about 512 tokens\n");
        assert_eq!(pace.line(&at("reply", 600, 60.0)), None);
        let long = pace.line(&at(&"a".repeat(500), 1, 0.0)).unwrap();
        assert!(long.starts_with(&format!("Preparing {}… ·", "a".repeat(399))));
    }
}
