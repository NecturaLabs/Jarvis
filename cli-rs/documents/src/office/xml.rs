use super::{MAX_BYTES, Result, require};
use std::fmt::Write;

pub(super) const W: &str = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
pub(super) const X: &str = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
pub(super) const REL: &str = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Ns {
    Word,
    Excel,
    Other,
}

#[derive(Clone)]
pub(super) struct Node {
    pub ns: Ns,
    tag: String,
    attrs: Vec<(String, String)>,
    pub text: String,
    pub children: Vec<Node>,
}

impl Node {
    pub fn parse(xml: &str, budget: &mut u32) -> Result<Self> {
        require(!xml.contains("<!DOCTYPE"))?;
        let tree = roxmltree::Document::parse_with_options(
            xml,
            roxmltree::ParsingOptions {
                allow_dtd: false,
                nodes_limit: *budget,
                entity_resolver: None,
            },
        )?;
        *budget = budget
            .checked_sub(tree.descendants().count() as u32)
            .ok_or("too many nodes")?;
        Self::copy(tree.root_element(), xml, 0)
    }

    fn copy(src: roxmltree::Node<'_, '_>, xml: &str, depth: usize) -> Result<Self> {
        require(depth < 96 && src.attributes().len() <= 256)?;
        let ns = match src.tag_name().namespace() {
            Some(W) => Ns::Word,
            Some(X) => Ns::Excel,
            _ => Ns::Other,
        };
        // Keep qualified names and local bindings, including prefixes used in
        // markup-compatibility attribute values.
        let tail = &xml[src.range().start + 1..];
        let tag = tail
            .split(['>', '/', ' ', '\t', '\r', '\n'])
            .next()
            .ok_or("tag")?
            .to_owned();
        let mut attrs = Vec::new();
        let mut bindings = 0;
        // Most elements bind no name of their own. Asking for each would take the square of their number.
        let head = src
            .first_child()
            .map_or(src.range().end, |n| n.range().start);
        let binds = depth == 0 || xml[src.range().start..head].contains("xmlns");
        for n in src.namespaces().filter(|_| binds) {
            bindings += 1;
            require(bindings <= 128)?;
            if src
                .parent_element()
                .and_then(|p| p.lookup_namespace_uri(n.name()))
                != Some(n.uri())
            {
                let key = n
                    .name()
                    .map_or_else(|| "xmlns".to_owned(), |p| format!("xmlns:{p}"));
                attrs.push((key, n.uri().to_owned()));
            }
        }
        for attr in src.attributes() {
            let name = xml[attr.range_qname()].to_owned();
            attrs.push((name, attr.value().to_owned()));
        }
        let mut text = String::new();
        let mut children = Vec::new();
        for child in src.children() {
            if child.is_element() {
                children.push(Self::copy(child, xml, depth + 1)?);
            } else if child.is_text() {
                text.push_str(child.text().unwrap_or(""));
            }
        }
        if !children.is_empty() {
            require(text.trim().is_empty())?;
            text.clear();
        }
        Ok(Self {
            ns,
            tag,
            attrs,
            text,
            children,
        })
    }

    pub fn qualified_name(&self) -> &str {
        &self.tag
    }
    pub fn name(&self) -> &str {
        self.tag.rsplit(':').next().unwrap_or_default()
    }
    pub fn is(&self, ns: Ns, name: &str) -> bool {
        self.ns == ns && self.name() == name
    }
    /// The attributes, without the names of namespaces.
    pub fn values(&mut self) -> impl Iterator<Item = (&str, &mut String)> {
        let bound = |key: &str| key == "xmlns" || key.starts_with("xmlns:");
        self.attrs
            .iter_mut()
            .filter(move |(key, _)| !bound(key))
            .map(|(key, value)| (key.as_str(), value))
    }
    /// What its namespaces are called, which any text can be.
    pub fn namespaces(&self) -> impl Iterator<Item = &str> {
        let bound = |key: &str| key == "xmlns" || key.starts_with("xmlns:");
        self.attrs
            .iter()
            .filter(move |(k, _)| bound(k))
            .map(|(_, v)| v.as_str())
    }
    /// Do something with this node and every one below it.
    pub fn each(&mut self, act: &mut dyn FnMut(&mut Self) -> Result<()>) -> Result<()> {
        act(self)?;
        self.children
            .iter_mut()
            .try_for_each(|child| child.each(act))
    }
    pub fn attr(&self, name: &str) -> Option<&str> {
        self.attrs
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }
    pub fn local_attr(&self, name: &str) -> Option<&str> {
        self.attrs
            .iter()
            .find(|(k, _)| k.rsplit(':').next() == Some(name))
            .map(|(_, v)| v.as_str())
    }
    pub fn remove(&mut self, name: &str) {
        self.attrs.retain(|(k, _)| k != name);
    }
    pub fn remove_local(&mut self, name: &str) {
        self.attrs
            .retain(|(k, _)| k.starts_with("xmlns:") || k.rsplit(':').next() != Some(name));
    }
    pub fn set(&mut self, name: &str, value: &str) {
        if let Some((_, v)) = self.attrs.iter_mut().find(|(k, _)| k == name) {
            *v = value.into();
        } else {
            self.attrs.push((name.into(), value.into()));
        }
    }
    pub fn clear(&mut self) {
        self.text.clear();
        self.children.clear();
        self.attrs
            .retain(|(k, _)| k == "xmlns" || k.starts_with("xmlns:"));
    }

    pub fn copy_size(&self) -> usize {
        std::mem::size_of::<Self>()
            + self.tag.len()
            + self.text.len()
            + self
                .attrs
                .iter()
                .map(|(k, v)| std::mem::size_of::<(String, String)>() + k.len() + v.len())
                .sum::<usize>()
            + self.children.iter().map(Self::copy_size).sum::<usize>()
    }

    pub fn child(&self, name: &str) -> Self {
        let tag = self
            .tag
            .split_once(':')
            .map_or_else(|| name.into(), |(p, _)| format!("{p}:{name}"));
        Self {
            tag,
            ns: self.ns,
            attrs: vec![],
            children: vec![],
            text: String::new(),
        }
    }
    pub fn add(&mut self, name: &str) -> &mut Self {
        self.children.push(self.child(name));
        self.children.last_mut().expect("new child")
    }
    pub fn set_text(&mut self, text: String) {
        if text.trim() != text {
            self.set("xml:space", "preserve");
        }
        self.text = text;
    }

    pub fn all(&self, ns: Ns, name: &str) -> Vec<&Self> {
        let mut result = vec![];
        self.collect(ns, name, &mut result);
        result
    }
    fn collect<'a>(&'a self, ns: Ns, name: &str, out: &mut Vec<&'a Self>) {
        if self.is(ns, name) {
            out.push(self);
        }
        for c in &self.children {
            c.collect(ns, name, out);
        }
    }
    // Only disjoint subtrees can be borrowed mutably. Callers reject nested
    // paragraphs, cells and other structures with ambiguous text ownership.
    pub fn many(&mut self, ns: Ns, name: &str) -> Vec<&mut Self> {
        let mut result = vec![];
        self.collect_mut(ns, name, &mut result);
        result
    }
    fn collect_mut<'a>(&'a mut self, ns: Ns, name: &str, out: &mut Vec<&'a mut Self>) {
        if self.is(ns, name) {
            out.push(self);
        } else {
            for c in &mut self.children {
                c.collect_mut(ns, name, out);
            }
        }
    }
    pub fn serialize(&self, out: &mut String) -> Result<()> {
        require(out.len() <= MAX_BYTES)?;
        write!(out, "<{}", self.tag)?;
        for (k, v) in &self.attrs {
            write!(out, " {k}=\"{}\"", escape(v))?;
        }
        if self.children.is_empty() && self.text.is_empty() {
            out.push_str("/>");
        } else {
            out.push('>');
            out.push_str(&escape(&self.text));
            for c in &self.children {
                c.serialize(out)?;
            }
            write!(out, "</{}>", self.tag)?;
        }
        Ok(())
    }
}

pub(super) fn escape(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\r', "&#13;")
        .replace('\n', "&#10;")
        .replace('\t', "&#9;")
}

#[test]
fn an_xml_part_nested_too_deep_is_refused_not_a_crash() {
    let deep = 100_000;
    let xml = "<a>".repeat(deep) + &"</a>".repeat(deep);
    assert!(Node::parse(&xml, &mut 200_000).is_err());
}
