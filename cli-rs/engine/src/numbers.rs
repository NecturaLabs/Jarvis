//! Numbers as the user reads them.

/// A count with a comma between thousands. `figures` adapts it to the user's setting.
pub fn grouped(count: u64) -> String {
    let digits = count.to_string();
    let mut out = String::new();
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// Write the numbers in `text` the way the user reads them: comma and dot swapped, or no
/// separator between thousands. Give it only text the CLI wrote, never a path or a reply.
pub fn figures(text: &str, format: &str) -> String {
    if !matches!(format, "dot" | "none") {
        return text.into();
    }
    let chars: Vec<char> = text.chars().collect();
    let digit = |i: Option<usize>| {
        i.and_then(|i| chars.get(i))
            .is_some_and(char::is_ascii_digit)
    };
    chars
        .iter()
        .enumerate()
        .filter_map(|(i, &c)| {
            let inside = digit(i.checked_sub(1)) && digit(Some(i + 1));
            match (c, format) {
                (',', "none") if inside => None,
                (',', "dot") if inside => Some('.'),
                ('.', "dot") if inside => Some(','),
                _ => Some(c),
            }
        })
        .collect()
}
