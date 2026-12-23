//! The pages this server writes itself, for whoever sees a shared artifact: `webchat/artifact_view.py`
//! in Rust. How they look is in `contracts/pages.json`.
//!
//! All that an account wrote is escaped. HTML of its own is a document of its own in a frame, so that
//! nothing in it reaches this site's address.

mod markdown;

use std::{borrow::Cow, collections::HashMap, sync::LazyLock};

use crate::store::artifacts::{Share, Viewer};

type Parts = HashMap<String, Vec<String>>;

static ALL: LazyLock<HashMap<String, Parts>> =
    LazyLock::new(|| serde_json::from_str(jarvis_contracts::PAGES).unwrap_or_default());

static PAGES: LazyLock<HashMap<&str, String>> = LazyLock::new(|| {
    let parts = ALL.get("artifact").into_iter().flatten();
    parts
        .map(|(name, lines)| (name.as_str(), lines.join("\n")))
        .collect()
});

/// What a document in a frame may do: its `rights`, the `scripts` that run and the rest of its `policy`.
pub fn rules(name: &str) -> &'static [String] {
    let rules = ALL.get("document").and_then(|parts| parts.get(name));
    rules.map_or(&[], Vec::as_slice)
}

/// A part of a page with each `{name}` filled in. What is filled in is not looked at again.
fn part(name: &str, with: &[(&str, &str)]) -> String {
    let mut rest = PAGES.get(name).map_or("", String::as_str);
    let mut filled = String::new();
    while let Some((before, after)) = rest.split_once('{') {
        filled.push_str(before);
        let (name, after) = after.split_once('}').unwrap_or((after, ""));
        let value = with.iter().find(|(known, _)| *known == name);
        filled.push_str(value.map_or("", |(_, value)| value));
        rest = after;
    }
    filled + rest
}

/// Words that mean nothing in HTML, not even within quotes.
fn escaped(words: &str) -> Cow<'_, str> {
    const MARKS: [char; 5] = ['&', '<', '>', '"', '\''];
    if !words.contains(MARKS) {
        return words.into();
    }
    let mut safe = String::with_capacity(words.len() + 16);
    for letter in words.chars() {
        match letter {
            '&' => safe.push_str("&amp;"),
            '<' => safe.push_str("&lt;"),
            '>' => safe.push_str("&gt;"),
            '"' => safe.push_str("&quot;"),
            '\'' => safe.push_str("&#x27;"),
            letter => safe.push(letter),
        }
    }
    safe.into()
}

/// The address of a shared HTML artifact's own document.
pub fn document(share: &Share) -> String {
    format!("/a/{}/document", share.id)
}

fn whole(title: &str, body: &str, right: &str) -> String {
    let title = escaped(title);
    part(
        "page",
        &[("title", &title), ("body", body), ("right", right)],
    )
}

/// The page of an artifact. `viewer` signed in only to see such pages, and may sign out there.
pub fn artifact(share: &Share, kind: &str, content: &str, viewer: Option<&Viewer>) -> String {
    let title = escaped(share.name());
    let content = match kind {
        "markdown" => markdown::html(content),
        _ => escaped(content).into_owned(),
    };
    let with = [
        ("title", title.as_ref()),
        ("content", &content),
        ("rights", &rules("rights").join(" ")),
        ("address", &document(share)),
    ];
    let content = part(kind, &with);
    let right = viewer.map_or_else(String::new, |viewer| {
        let (who, id) = (escaped(viewer.name()), escaped(&share.id));
        part("visitor", &[("who", &who), ("id", &id)])
    });
    let path = escaped(&share.path);
    let body = part(
        "artifact",
        &[
            ("title", &title),
            ("path", &path),
            ("kind", kind),
            ("content", &content),
        ],
    );
    whole(share.name(), &body, &right)
}

/// What someone sees who may not see an artifact, or did not say yet who they are.
pub fn gate(share: &Share, google: bool, discord: bool, viewer: Option<&Viewer>) -> String {
    let id = escaped(&share.id);
    let mut actions: Vec<_> = [("google", google), ("discord", discord)]
        .into_iter()
        .filter(|(_, has)| *has)
        .map(|(name, _)| part(name, &[("id", &id)]))
        .collect();
    let unavailable = if actions.is_empty() {
        part("unavailable", &[])
    } else {
        String::new()
    };
    let notice = if let Some(viewer) = viewer {
        actions.push(part("switch", &[("id", &id)]));
        part("signed_in", &[("who", &escaped(viewer.name()))])
    } else {
        part("signed_out", &[])
    };
    let actions = if actions.is_empty() {
        String::new()
    } else {
        part("actions", &[("actions", &actions.join(" "))])
    };
    let with = [
        ("notice", notice.as_str()),
        ("unavailable", &unavailable),
        ("actions", &actions),
    ];
    whole(&part("gate_title", &[]), &part("gate", &with), "")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn what_is_filled_in_is_not_filled_in_again() {
        let said = part("signed_in", &[("who", "{who} {"), ("id", "x")]);
        assert!(said.contains("<strong>{who} {</strong>"), "{said}");
        assert_eq!(
            escaped("a <b c=\"d\">'&'"),
            "a &lt;b c=&quot;d&quot;&gt;&#x27;&amp;&#x27;"
        );
    }
}
