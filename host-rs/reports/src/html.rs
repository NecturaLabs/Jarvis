//! HTML under construction, and the words a reader of it sees.

use crate::{LARGEST_PAGE, Result, page_too_large};

#[derive(Default)]
pub struct Html {
    pub text: String,
    /// What was shown so far, to find what Markdown would leave out.
    pub shown: String,
}

impl Html {
    /// Markup of our own.
    pub fn tag(&mut self, markup: &str) {
        self.text.push_str(markup);
        self.shown.push(' ');
    }

    /// Text that is not ours. It cannot begin or end an element, or the value of an attribute.
    pub fn say(&mut self, text: &str) {
        self.text.push_str(&escaped(text));
        self.shown.push_str(text);
    }

    /// Text in a `span` of `class`, which may be a part of a word.
    pub fn say_as(&mut self, class: &str, text: &str) {
        self.text.push_str("<span class=\"");
        self.text.push_str(class);
        self.text.push_str("\">");
        self.say(text);
        self.text.push_str("</span>");
    }

    /// Notes what a reader sees elsewhere: in an attribute or a drawing.
    pub fn seen(&mut self, text: &str) {
        self.shown.push(' ');
        self.shown.push_str(text);
        self.shown.push(' ');
    }

    /// Asked wherever something repeats, so that a small text cannot make a huge page.
    pub fn fits(&self) -> Result<()> {
        if self.text.len() > LARGEST_PAGE {
            return Err(page_too_large());
        }
        Ok(())
    }
}

/// Whether nobody sees that `c` is there, though a program that reads the page does.
fn is_hidden(c: char) -> bool {
    matches!(c, '\u{ad}' | '\u{34f}' | '\u{61c}' | '\u{115f}' | '\u{1160}' | '\u{17b4}' | '\u{17b5}'
        | '\u{180b}'..='\u{180f}' | '\u{200b}' | '\u{202a}'..='\u{202e}' | '\u{2060}'..='\u{206f}'
        | '\u{3164}' | '\u{feff}' | '\u{ffa0}' | '\u{fff0}'..='\u{fffb}' | '\u{1bca0}'..='\u{1bca3}'
        | '\u{1d173}'..='\u{1d17a}' | '\u{e0000}'..='\u{e0fff}')
}

/// Whether `c` is unseen itself but changes the letters beside it. One is enough for that.
fn is_joint(c: char) -> bool {
    matches!(c, '\u{200c}'..='\u{200f}' | '\u{fe00}'..='\u{fe0f}')
}

/// Text for a page, without what could carry a message that no reader sees.
pub fn escaped(text: &str) -> String {
    let mut safe = String::with_capacity(text.len() + text.len() / 8);
    let mut after_joint = false;
    for c in text.chars() {
        if is_hidden(c) || (after_joint && is_joint(c)) {
            continue;
        }
        after_joint = is_joint(c);
        match c {
            '&' => safe.push_str("&amp;"),
            '<' => safe.push_str("&lt;"),
            '>' => safe.push_str("&gt;"),
            '"' => safe.push_str("&quot;"),
            '\'' => safe.push_str("&#39;"),
            _ => safe.push(c),
        }
    }
    safe
}

/// Whether a link may lead to `address`: another site, a letter, or a place on the page.
pub fn leads_somewhere_safe(address: &str) -> bool {
    let address = address.to_ascii_lowercase();
    ["https://", "http://", "mailto:"].iter().any(|scheme| {
        address
            .strip_prefix(scheme)
            .is_some_and(|rest| !rest.is_empty())
    })
}

/// Cut at `most` characters, with a sign that something is missing.
pub fn cut(text: &str, most: usize) -> String {
    if text.chars().count() <= most {
        return text.to_owned();
    }
    let kept: String = text.chars().take(most - 1).collect();
    kept.trim_end().to_owned() + "…"
}
