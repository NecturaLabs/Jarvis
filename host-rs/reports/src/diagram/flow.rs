//! What a flowchart says: its nodes, what links them and the groups they stand in.

use std::collections::HashMap;

use super::{
    links::{self, Link, after_quotes},
    uncommented, words,
};

const MOST_NODES: usize = 60;
const MOST_LINKS: usize = 120;
const LONGEST_LABEL: usize = 160;

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Way {
    Down,
    Up,
    Right,
    Left,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Shape {
    Box,
    Round,
    Stadium,
    Diamond,
    Circle,
    Cylinder,
    Hexagon,
}

pub struct Node {
    pub label: String,
    pub shape: Shape,
    pub group: Option<usize>,
}

pub struct Group {
    pub title: String,
    pub inside: Option<usize>,
}

pub struct Flow {
    pub way: Way,
    pub nodes: Vec<Node>,
    /// From one node to another, by their places in `nodes`.
    pub links: Vec<(usize, usize, Link)>,
    pub groups: Vec<Group>,
}

const SHAPES: [(&str, &[&str], Shape); 12] = [
    ("(((", &[")))"], Shape::Circle),
    ("([", &["])"], Shape::Stadium),
    ("[(", &[")]"], Shape::Cylinder),
    ("((", &["))"], Shape::Circle),
    ("{{", &["}}"], Shape::Hexagon),
    ("[[", &["]]"], Shape::Box),
    ("[/", &["/]", "\\]"], Shape::Box),
    ("[\\", &["\\]", "/]"], Shape::Box),
    ("[", &["]"], Shape::Box),
    ("(", &[")"], Shape::Round),
    ("{", &["}"], Shape::Diamond),
    (">", &["]"], Shape::Box),
];
/// Statements about colours, clicks and helpers. The text below the drawing has them.
const LOOKS: [&str; 5] = ["style", "classDef", "class", "click", "linkStyle"];

#[derive(Default)]
struct Reader {
    known: HashMap<String, usize>,
    nodes: Vec<Node>,
    links: Vec<(usize, usize, Link)>,
    groups: Vec<Group>,
    names: Vec<String>,
    /// The groups that are open.
    within: Vec<usize>,
}

fn way(word: &str) -> Option<Way> {
    Some(match word {
        "TD" | "TB" => Way::Down,
        "BT" => Way::Up,
        "LR" => Way::Right,
        "RL" => Way::Left,
        _ => return None,
    })
}

pub fn read<'a>(header: &'a str, lines: impl Iterator<Item = &'a str>) -> Option<Flow> {
    let header = header.trim();
    let word = header.split([' ', '\t', ';']).next().unwrap_or_default();
    let (way, first) = match way(word) {
        Some(way) => (way, &header[word.len()..]),
        None => (Way::Down, header),
    };
    let mut reader = Reader::default();
    for line in std::iter::once(first).chain(lines) {
        reader.line(line)?;
    }
    // A link to a whole group would be drawn to a box of the same name.
    let is_mixed = reader
        .names
        .iter()
        .any(|name| reader.known.contains_key(name));
    if reader.nodes.is_empty() || is_mixed || !reader.within.is_empty() {
        return None;
    }
    Some(Flow {
        way,
        nodes: reader.nodes,
        links: reader.links,
        groups: reader.groups,
    })
}

/// The name of a node at the start of `text`.
fn name(text: &str) -> Option<&str> {
    let is_letter = |c: char| c.is_alphanumeric() || c == '_';
    let mut letters = text.char_indices().peekable();
    letters.next_if(|(_, c)| is_letter(*c))?;
    let mut end = text.chars().next()?.len_utf8();
    while let Some((at, c)) = letters.next() {
        let joins = matches!(c, '-' | '.') && letters.peek().is_some_and(|(_, c)| is_letter(*c));
        if !is_letter(c) && !joins {
            break;
        }
        end = at + c.len_utf8();
    }
    Some(&text[..end])
}

/// Where a label ends that began before `text`: the start and the end of its closing marks.
fn close(text: &str, closers: &[&str]) -> Option<(usize, usize)> {
    let from = after_quotes(text, 0)?;
    let mut nested = Vec::new();
    for (at, c) in text[from..].char_indices() {
        let at = from + at;
        if nested.is_empty()
            && let Some(closer) = closers
                .iter()
                .find(|closer| text[at..].starts_with(**closer))
        {
            return Some((at, at + closer.len()));
        }
        match c {
            '(' => nested.push(')'),
            '[' => nested.push(']'),
            '{' => nested.push('}'),
            _ if nested.last() == Some(&c) => {
                nested.pop();
            }
            _ => {}
        }
    }
    None
}

/// The first word of `line` when the rest says something of it: `style` in `style --> b` is a node.
fn is_about_looks(line: &str) -> bool {
    let Some((word, rest)) = line.split_once([' ', '\t']) else {
        return false;
    };
    let rest = rest.trim_start();
    LOOKS.contains(&word) && links::read(rest).is_none() && !rest.starts_with('&')
}

impl Reader {
    fn line(&mut self, line: &str) -> Option<()> {
        let mut rest = uncommented(line);
        loop {
            rest = rest.trim_start_matches([' ', '\t', ';']);
            if rest.is_empty() {
                return Some(());
            }
            let word = rest.split([' ', '\t', ';', ':']).next().unwrap_or_default();
            // Helpers for who cannot see the drawing, the way of a group, and looks.
            if is_about_looks(rest)
                || matches!(word, "accTitle" | "accDescr")
                || word == "direction" && way(rest[word.len()..].trim()).is_some()
            {
                return Some(());
            }
            let after = &rest[word.len()..];
            if word.eq_ignore_ascii_case("subgraph") {
                let (title, others) = after.split_once(';').unwrap_or((after, ""));
                self.open(title.trim())?;
                rest = others;
            } else if word.eq_ignore_ascii_case("end") && links::read(after.trim_start()).is_none()
            {
                self.within.pop()?;
                rest = after;
            } else {
                rest = self.statement(rest)?;
            }
        }
    }

    fn open(&mut self, named: &str) -> Option<()> {
        let titled = named
            .split_once('[')
            .and_then(|(id, title)| Some((id.trim(), title.strip_suffix(']')?)))
            .filter(|(id, _)| !id.is_empty() && !id.starts_with('"'));
        let (id, title) = titled.unwrap_or((named, named));
        let title = words(title);
        if title.chars().count() > 60 || title.contains('\n') {
            return None;
        }
        self.names.push(words(id));
        self.groups.push(Group {
            title,
            inside: self.within.last().copied(),
        });
        self.within.push(self.groups.len() - 1);
        Some(())
    }

    /// Nodes and the links between them. What follows it is given back.
    fn statement<'a>(&mut self, line: &'a str) -> Option<&'a str> {
        let (mut from, mut rest) = self.nodes_at(line)?;
        loop {
            rest = rest.trim_start();
            if rest.is_empty() || rest.starts_with(';') {
                return Some(rest);
            }
            let (link, length) = links::read(rest)?;
            let (to, after) = self.nodes_at(&rest[length..])?;
            for &one in &from {
                for &other in &to {
                    if self.links.len() == MOST_LINKS {
                        return None;
                    }
                    self.links.push((one, other, link.clone()));
                }
            }
            (from, rest) = (to, after);
        }
    }

    /// `A & B`: the nodes on one side of a link.
    fn nodes_at<'a>(&mut self, mut line: &'a str) -> Option<(Vec<usize>, &'a str)> {
        let mut found = Vec::new();
        loop {
            let (node, rest) = self.node(line.trim_start())?;
            found.push(node);
            match rest.trim_start().strip_prefix('&') {
                Some(more) => line = more,
                None => return Some((found, rest)),
            }
        }
    }

    fn node<'a>(&mut self, line: &'a str) -> Option<(usize, &'a str)> {
        let id = name(line)?;
        let mut rest = &line[id.len()..];
        let mut given = None;
        let opened = rest.trim_start();
        let shapes = SHAPES.iter().filter(|(open, ..)| {
            opened.starts_with(open) && (*open != ">" || opened.len() == rest.len())
        });
        let mut is_open = false;
        for (open, closers, shape) in shapes {
            is_open = true;
            let inside = &opened[open.len()..];
            if let Some((end, after)) = close(inside, closers) {
                given = Some((words(&inside[..end]), *shape));
                rest = &inside[after..];
                break;
            }
        }
        if is_open && given.is_none() {
            return None;
        }
        if let Some(class) = rest.strip_prefix(":::") {
            rest = &class[name(class)?.len()..];
        }
        let at = match self.known.get(id) {
            Some(&at) => at,
            None if self.nodes.len() == MOST_NODES => return None,
            None => {
                self.nodes.push(Node {
                    label: id.to_owned(),
                    shape: Shape::Box,
                    group: None,
                });
                self.known.insert(id.to_owned(), self.nodes.len() - 1);
                self.nodes.len() - 1
            }
        };
        let node = &mut self.nodes[at];
        node.group = node.group.or(self.within.last().copied());
        if let Some((label, shape)) = given {
            if label.chars().count() > LONGEST_LABEL {
                return None;
            }
            node.shape = shape;
            if !label.is_empty() {
                node.label = label;
            }
        }
        Some((at, rest))
    }
}
