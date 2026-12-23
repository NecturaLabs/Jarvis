//! A long text in parts that each fit one result.

use std::ops::Range;

use jarvis_tools_web::text::cut_inert;

/// Where each part of `text` lies. A part has at most `room` characters once its angle brackets are
/// spelled out, and ends at a line end in its second half when there is one. The first part has the room
/// `first`.
pub fn bounds(text: &str, room: usize, first: usize) -> Vec<Range<usize>> {
    let mut parts = Vec::new();
    let mut start = 0;
    loop {
        let rest = &text[start..];
        let fits = cut_inert(rest, if parts.is_empty() { first } else { room });
        if fits.len() == rest.len() {
            break;
        }
        let half = fits.chars().count() / 2;
        let half = fits.char_indices().nth(half).map_or(0, |(at, _)| at);
        let line = fits[half..].rfind('\n').map(|at| half + at + 1);
        let end = start + line.unwrap_or(fits.len());
        parts.push(start..end);
        start = end;
    }
    parts.push(start..text.len());
    parts
}
