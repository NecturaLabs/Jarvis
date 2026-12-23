//! Paths as text, as Python's `PurePosixPath` reads them. No file is looked at.

/// A path without what says nothing: `.`, and a slash that is written twice. `..` stays.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Pure<'a> {
    root: &'static str,
    pub parts: Vec<&'a str>,
}

impl<'a> Pure<'a> {
    pub fn new(path: &'a str) -> Self {
        let root = match path.bytes().take_while(|byte| *byte == b'/').count() {
            0 => "",
            2 => "//",
            _ => "/",
        };
        let parts = path.split('/').filter(|part| !matches!(*part, "" | "."));
        Self {
            root,
            parts: parts.collect(),
        }
    }

    /// `self / other`.
    pub fn join(&self, other: &'a str) -> Self {
        let mut other = Self::new(other);
        if other.root.is_empty() {
            other.root = self.root;
            other.parts.splice(..0, self.parts.iter().copied());
        }
        other
    }

    pub fn has_dots(&self) -> bool {
        self.parts.contains(&"..")
    }

    /// The path below `folder`; nothing when it is not there.
    pub fn below(&self, folder: &Pure) -> Option<String> {
        if self.root != folder.root {
            return None;
        }
        let rest = self.parts.strip_prefix(&folder.parts[..])?;
        Some(if rest.is_empty() {
            ".".into()
        } else {
            rest.join("/")
        })
    }

    /// Whether it is `folder` or below it, with nothing in it that leads up again.
    pub fn is_inside(&self, folder: &Pure) -> bool {
        self.below(folder).is_some() && !self.has_dots()
    }

    pub fn parent(mut self) -> Self {
        self.parts.pop();
        self
    }

    pub fn name(&self) -> &'a str {
        self.parts.last().copied().unwrap_or_default()
    }

    pub fn text(&self) -> String {
        let text = format!("{}{}", self.root, self.parts.join("/"));
        if text.is_empty() { ".".into() } else { text }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_path_is_read_as_python_reads_it() {
        let root = Pure::new("/workspace");
        for (value, whole, below) in [
            ("shop/a.md", "/workspace/shop/a.md", Some("shop/a.md")),
            ("./shop//a.md/", "/workspace/shop/a.md", Some("shop/a.md")),
            ("/workspace", "/workspace", Some(".")),
            ("/workspace2/a", "/workspace2/a", None),
            ("//workspace/a", "//workspace/a", None),
            ("///workspace/a", "/workspace/a", Some("a")),
            ("../a", "/workspace/../a", Some("../a")),
        ] {
            let path = root.join(value);
            assert_eq!(path.text(), whole);
            assert_eq!(path.below(&root).as_deref(), below);
        }
        assert!(!root.join("../a").is_inside(&root));
        assert_eq!(Pure::new("a/b").parent().text(), "a");
        assert_eq!(Pure::new("a").parent().text(), ".");
    }
}
