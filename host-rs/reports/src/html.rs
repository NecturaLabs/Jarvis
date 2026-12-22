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

pub fn escaped(text: &str) -> String {
    let mut safe = String::with_capacity(text.len() + text.len() / 8);
    for c in text.chars() {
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
