//! HTML under construction, and the words a reader of it sees.

use std::cell::LazyCell;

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
        let before = self.shown.chars().next_back();
        self.text.push_str(&escaped_after(before, text));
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

/// Whether `c`, which is unseen itself, changes how the letters beside it look. Any other could carry
/// a message. `before` is the letter that it follows, and `next` comes after it.
fn has_effect(c: char, before: Option<char>, next: Option<char>, from_right: bool) -> bool {
    let after = |is: fn(char) -> bool| before.is_some_and(is);
    match c {
        // As a picture or as text.
        '\u{fe0e}' | '\u{fe0f}' => {
            let is_key = |c| matches!(c, '0'..='9' | '#' | '*');
            after(is_emoji) || (after(is_key) && next == Some('\u{20e3}'))
        }
        '\u{200c}' => after(is_joined),
        '\u{200d}' => after(is_joined) || after(is_emoji) || before == Some('\u{fe0f}'),
        // Where signs and foreign words stand beside letters that are written from the right.
        '\u{200e}' | '\u{200f}' => from_right && !after(is_joint),
        _ => false,
    }
}

fn is_joint(c: char) -> bool {
    matches!(c, '\u{200c}'..='\u{200f}' | '\u{fe00}'..='\u{fe0f}')
}

fn is_emoji(c: char) -> bool {
    matches!(c, '©' | '®' | '\u{203c}' | '\u{2049}' | '\u{2122}' | '\u{2139}'
        | '\u{2190}'..='\u{21ff}' | '\u{2300}'..='\u{23ff}' | '\u{24c2}' | '\u{25a0}'..='\u{27bf}'
        | '\u{2934}' | '\u{2935}' | '\u{2b00}'..='\u{2bff}' | '\u{3030}' | '\u{303d}' | '\u{3297}'
        | '\u{3299}' | '\u{1f000}'..='\u{1faff}')
}

/// Whether `c` belongs to a script whose letters join: from Arabic to N'Ko, those of India and its
/// neighbours, Khmer and Mongolian.
fn is_joined(c: char) -> bool {
    matches!(c, '\u{600}'..='\u{109f}' | '\u{1780}'..='\u{18af}' | '\u{a840}'..='\u{abff}'
        | '\u{fb50}'..='\u{fdff}' | '\u{fe70}'..='\u{fefc}')
}

/// Whether `c` is of a script that is written from the right, such as Hebrew and Arabic.
pub fn is_from_right(c: char) -> bool {
    matches!(c, '\u{590}'..='\u{8ff}' | '\u{fb1d}'..='\u{fdff}' | '\u{fe70}'..='\u{fefc}')
}

/// Text for a page, without what could carry a message that no reader sees.
pub fn escaped(text: &str) -> String {
    escaped_after(None, text)
}

/// The same for text that stands right after the letter `before`.
fn escaped_after(mut before: Option<char>, text: &str) -> String {
    let mut safe = String::with_capacity(text.len() + text.len() / 8);
    let from_right = LazyCell::new(|| text.chars().any(is_from_right));
    let mut letters = text.chars().peekable();
    while let Some(c) = letters.next() {
        let next = letters.peek().copied();
        if is_hidden(c) || (is_joint(c) && !has_effect(c, before, next, *from_right)) {
            continue;
        }
        before = Some(c);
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
