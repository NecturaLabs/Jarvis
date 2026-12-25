//! Markdown as the elements that the style knows. HTML in it is text like any other.

use std::{cell::LazyCell, collections::HashSet};

use pulldown_cmark::{CodeBlockKind, Event, HeadingLevel, Options, Parser, Tag};

use crate::{
    Kind, Result, Source, Wrong,
    chart::Chart,
    code, diagram,
    html::{Html, cut, escaped, leads_somewhere_safe},
    icons::{CHECK, CODE, OPEN, SELECT},
};

/// How deep quotes and lists may lie in each other. A browser draws no more of it either.
const DEEPEST: usize = 32;
/// Of a column's name, which each of its cells repeats for a narrow screen.
const LONGEST_COLUMN: usize = 60;
const MOST_FIGURES: usize = 6;
const LONGEST_FIGURE: usize = 60;

/// Where a text stands.
pub struct Place<'a> {
    /// In the section that opens the page, whose first quote is what the page comes down to.
    pub first: bool,
    pub kind: Kind,
    pub name: &'a str,
    pub sources: &'a [Source],
    pub ids: &'a [String],
}

enum Node<'a> {
    Text(String),
    Code(String),
    Space,
    Break,
    Rule,
    Task(bool),
    In(Tag<'a>, Vec<Self>),
}

pub fn render(html: &mut Html, content: &str, place: &Place<'_>) -> Result<()> {
    let nodes = tree(content)?;
    let before = html.shown.len();
    let mut nodes = &nodes[..];
    if let (true, [Node::In(Tag::BlockQuote(_), inside), rest @ ..]) = (place.first, nodes) {
        html.tag("  <div class=\"lead\">");
        html.tag(&CHECK.drawn(21));
        html.tag("<div>");
        blocks(html, inside, place)?;
        html.tag("</div></div>\n");
        nodes = rest;
    }
    blocks(html, nodes, place)?;
    let unseen = unseen(content, &html.shown[before..]);
    for line in unseen {
        html.tag("<p>");
        html.say(line);
        html.tag("</p>\n");
        html.fits()?;
    }
    Ok(())
}

/// The lines of which Markdown shows not every word: the address of a name nobody links to, or a
/// cell beyond the last column. The page is to show all that it carries.
fn unseen<'a>(content: &'a str, shown: &str) -> Vec<&'a str> {
    let shown: HashSet<&str> = words(shown).collect();
    let is_seen = |line: &&str| {
        let entities = LazyCell::new(|| entities(line));
        words(unmarked(line)).all(|word| shown.contains(word) || entities.contains(word))
    };
    let lines = content.lines().filter(|line| !is_seen(line));
    lines.map(str::trim).collect()
}

fn words(text: &str) -> impl Iterator<Item = &str> {
    let words = text.split(|c: char| !c.is_alphanumeric());
    words.filter(|word| !word.is_empty())
}

/// A line without the marks of its quotes, lists and tasks: their numbers are not words.
fn unmarked(line: &str) -> &str {
    let mut rest = line.trim_start();
    loop {
        let digits = rest.trim_start_matches(|c: char| c.is_ascii_digit());
        let after = if digits.len() < rest.len() {
            digits.strip_prefix(['.', ')'])
        } else {
            let task = ["[x]", "[X]", "[ ]"]
                .iter()
                .find_map(|mark| rest.strip_prefix(mark));
            task.or_else(|| rest.strip_prefix(['>', '-', '+', '*', '#']))
        };
        match after {
            Some(after) => rest = after.trim_start(),
            None => return rest,
        }
    }
}

/// The names of characters in `line`, such as that in `&nbsp;`, and their numbers.
fn entities(line: &str) -> HashSet<&str> {
    let named = line.split('&').skip(1);
    let names = named.filter_map(|from| Some(from.split_once(';')?.0));
    names
        .map(|name| name.strip_prefix('#').unwrap_or(name))
        .collect()
}

fn tree(content: &str) -> Result<Vec<Node<'_>>> {
    let options =
        Options::ENABLE_TABLES | Options::ENABLE_STRIKETHROUGH | Options::ENABLE_TASKLISTS;
    let mut open: Vec<(Tag<'_>, Vec<Node<'_>>)> = Vec::new();
    let mut nodes = Vec::new();
    for event in Parser::new_ext(content, options) {
        let node = match event {
            Event::Start(tag) => {
                if open.len() == DEEPEST {
                    return Err(Wrong::new(
                        "The lists or quotes of a section lie too deep in each other.",
                    ));
                }
                open.push((tag, std::mem::take(&mut nodes)));
                continue;
            }
            Event::End(_) => {
                let Some((tag, before)) = open.pop() else {
                    continue;
                };
                Node::In(tag, std::mem::replace(&mut nodes, before))
            }
            // Models break the lines of a table's cell with it.
            Event::InlineHtml(html) if is_break(&html) => Node::Break,
            Event::Text(text) | Event::Html(text) | Event::InlineHtml(text) => {
                if let Some(Node::Text(before)) = nodes.last_mut() {
                    before.push_str(&text);
                    continue;
                }
                Node::Text(text.into_string())
            }
            Event::Code(code) | Event::InlineMath(code) | Event::DisplayMath(code) => {
                Node::Code(code.into_string())
            }
            Event::FootnoteReference(name) => Node::Text(format!("[^{name}]")),
            Event::SoftBreak => Node::Space,
            Event::HardBreak => Node::Break,
            Event::Rule => Node::Rule,
            Event::TaskListMarker(done) => Node::Task(done),
        };
        nodes.push(node);
    }
    Ok(nodes)
}

fn is_break(html: &str) -> bool {
    let name = html.trim_start_matches('<').trim_end_matches('>');
    name.trim_end_matches('/').trim().eq_ignore_ascii_case("br")
}

fn blocks(html: &mut Html, nodes: &[Node<'_>], place: &Place<'_>) -> Result<()> {
    let mut rest = nodes;
    while let [node, after @ ..] = rest {
        if place.kind == Kind::Plan {
            let left = phases(html, rest, place)?;
            if left.len() < rest.len() {
                rest = left;
                continue;
            }
        }
        block(html, node, place)?;
        html.fits()?;
        rest = after;
    }
    Ok(())
}

/// Writes the phases that `nodes` begins with, and returns what comes after them. A phase is a heading
/// with a list of tasks below it. How far it has come follows from the tasks.
fn phases<'a, 'n>(
    html: &mut Html,
    nodes: &'a [Node<'n>],
    place: &Place<'_>,
) -> Result<&'a [Node<'n>]> {
    let mut rest = nodes;
    while let Some((heading, notes, tasks, after)) = phase(rest) {
        if rest.len() == nodes.len() {
            html.tag("<ol class=\"stages\">\n");
        }
        let done = tasks
            .iter()
            .filter(|&item| task(item) == Some(true))
            .count();
        let state = match done {
            0 => "Planned",
            _ if done == tasks.len() => "Complete",
            _ => "In progress",
        };
        html.tag("  <li>\n<details open=\"\"><summary><span>");
        inline(html, heading, place)?;
        html.tag(&format!(
            "</span><span class=\"badge\" data-state=\"{state}\">{state}</span>"
        ));
        html.tag(&OPEN.drawn(17));
        html.tag("</summary>\n");
        for note in notes {
            block(html, note, place)?;
        }
        task_list(html, tasks, place)?;
        html.tag("</details></li>\n");
        html.fits()?;
        rest = after;
    }
    if rest.len() < nodes.len() {
        html.tag("</ol>\n");
    }
    Ok(rest)
}

type Phase<'a, 'n> = (
    &'a [Node<'n>],
    &'a [Node<'n>],
    &'a [Node<'n>],
    &'a [Node<'n>],
);

fn phase<'a, 'n>(nodes: &'a [Node<'n>]) -> Option<Phase<'a, 'n>> {
    let [Node::In(Tag::Heading { .. }, heading), after @ ..] = nodes else {
        return None;
    };
    let is_note = |node: &Node<'_>| matches!(node, Node::In(Tag::Paragraph, _));
    let notes = after.iter().take_while(|node| is_note(node)).count();
    let (notes, after) = after.split_at(notes);
    match after {
        [Node::In(Tag::List(None), items), after @ ..] if are_tasks(items) => {
            Some((heading, notes, items, after))
        }
        _ => None,
    }
}

fn are_tasks(items: &[Node<'_>]) -> bool {
    !items.is_empty() && items.iter().all(|item| task(item).is_some())
}

/// Whether the task of a list's item is done, or None when it is no task.
fn task(item: &Node<'_>) -> Option<bool> {
    match item {
        Node::Task(done) => Some(*done),
        Node::In(Tag::Item | Tag::Paragraph, inside) => task(inside.first()?),
        _ => None,
    }
}

fn task_list(html: &mut Html, items: &[Node<'_>], place: &Place<'_>) -> Result<()> {
    html.tag("<ul class=\"tasks\">\n");
    for item in items {
        let state = if task(item) == Some(true) {
            "Done"
        } else {
            "To do"
        };
        html.tag(&format!("  <li><span>{state}</span> <div>"));
        if let Node::In(_, inside) = item {
            mixed(html, inside, place)?;
        }
        html.tag("</div></li>\n");
        html.fits()?;
    }
    html.tag("</ul>\n");
    Ok(())
}

fn block(html: &mut Html, node: &Node<'_>, place: &Place<'_>) -> Result<()> {
    let Node::In(tag, inside) = node else {
        if matches!(node, Node::Rule) {
            html.tag("<hr>\n");
            return Ok(());
        }
        return inline(html, std::slice::from_ref(node), place);
    };
    match tag {
        Tag::Paragraph | Tag::HtmlBlock => {
            html.tag("  <p>");
            inline(html, inside, place)?;
            html.tag("</p>\n");
        }
        Tag::Heading { level, .. } => {
            let name = match level {
                HeadingLevel::H1 | HeadingLevel::H2 | HeadingLevel::H3 => "h3",
                HeadingLevel::H4 => "h4",
                HeadingLevel::H5 => "h5",
                HeadingLevel::H6 => "h6",
            };
            html.tag(&format!("  <{name}>"));
            inline(html, inside, place)?;
            html.tag(&format!("</{name}>\n"));
        }
        Tag::BlockQuote(_) => {
            html.tag("<blockquote>\n");
            blocks(html, inside, place)?;
            html.tag("</blockquote>\n");
        }
        Tag::CodeBlock(kind) => {
            let info = match kind {
                CodeBlockKind::Fenced(info) => info.trim(),
                CodeBlockKind::Indented => "",
            };
            fenced(html, info, &words_of(inside), place);
        }
        Tag::List(None) if are_tasks(inside) => task_list(html, inside, place)?,
        Tag::List(start) => {
            let (open, close) = match start {
                Some(1) => ("<ol>\n".to_owned(), "</ol>\n"),
                Some(first) => (format!("<ol start=\"{first}\">\n"), "</ol>\n"),
                None => ("<ul>\n".to_owned(), "</ul>\n"),
            };
            html.tag(&open);
            for item in inside {
                html.tag("  <li>");
                if let Node::In(_, inside) = item {
                    mixed(html, inside, place)?;
                }
                html.tag("</li>\n");
                html.fits()?;
            }
            html.tag(close);
        }
        Tag::Table(_) => table(html, inside, place)?,
        _ => inline(html, std::slice::from_ref(node), place)?,
    }
    Ok(())
}

/// What an item of a list holds: words, then perhaps blocks. A single paragraph needs no element.
fn mixed(html: &mut Html, nodes: &[Node<'_>], place: &Place<'_>) -> Result<()> {
    match nodes {
        [Node::In(Tag::Paragraph, inside)] => inline(html, inside, place),
        [Node::In(Tag::Paragraph, inside), rest @ ..] if task(&nodes[0]).is_some() => {
            inline(html, inside, place)?;
            blocks(html, rest, place)
        }
        _ => blocks(html, nodes, place),
    }
}

fn fenced(html: &mut Html, info: &str, code: &str, place: &Place<'_>) {
    let language = info.split_whitespace().next().unwrap_or_default();
    if info == "figures"
        && let Some(figures) = figures(code)
    {
        html.tag("<dl class=\"highlights\">\n");
        for (label, value) in figures {
            html.tag("  <div><dt>");
            html.say(label);
            html.tag("</dt><dd>");
            html.say(value);
            html.tag("</dd></div>\n");
        }
        html.tag("</dl>\n");
        html.seen(info);
        return;
    }
    if info == "chart"
        && let Some(chart) = Chart::read(code)
    {
        chart.draw(html);
        // Every name and number of it is in the drawing or the table below.
        html.seen(info);
        html.seen(code);
        return;
    }
    let is_diagram = info == "mermaid";
    if is_diagram && let Some(drawing) = diagram::read(code) {
        drawing.show(html, code);
        html.seen(info);
        return;
    }
    let label = if info.is_empty() { place.name } else { info };
    html.tag("<figure class=\"snippet\"><figcaption>");
    html.tag(&CODE.drawn(17));
    html.say(if is_diagram {
        diagram::name(code)
    } else {
        code::name(info)
    });
    html.seen(info);
    html.tag("\n  <button hidden=\"\" class=\"select-code\">");
    html.tag(&SELECT.drawn(17));
    html.tag("Select code</button></figcaption>\n");
    html.tag(&format!("  <pre aria-label=\"{}\"><code>", escaped(label)));
    code::say(html, language, code.trim_end_matches('\n'));
    html.tag("</code></pre>\n</figure>\n");
}

/// `label: value` on each line, for a row of large numbers.
fn figures(code: &str) -> Option<Vec<(&str, &str)>> {
    let lines = code.lines().filter(|line| !line.trim().is_empty());
    let figures: Vec<_> = lines
        .map(|line| {
            let (label, value) = line.split_once(':')?;
            let (label, value) = (label.trim(), value.trim());
            let fits = |text: &str| (1..=LONGEST_FIGURE).contains(&text.chars().count());
            (fits(label) && fits(value)).then_some((label, value))
        })
        .collect::<Option<_>>()?;
    (1..=MOST_FIGURES)
        .contains(&figures.len())
        .then_some(figures)
}

fn table(html: &mut Html, rows: &[Node<'_>], place: &Place<'_>) -> Result<()> {
    let label = escaped(place.name);
    html.tag(&format!(
        "  <div class=\"scroll\" tabindex=\"0\" role=\"region\" aria-label=\"{label}\">\n\
         <table aria-label=\"{label}\">\n<thead>\n  <tr>"
    ));
    let (heads, body) = rows.split_at(rows.len().min(1));
    let mut columns = Vec::new();
    for cell in heads.iter().flat_map(cells) {
        columns.push(escaped(&cut(words_of(cell).trim(), LONGEST_COLUMN)));
        html.tag("<th scope=\"col\">");
        inline(html, cell, place)?;
        html.tag("</th>");
    }
    html.tag("</tr>\n</thead>\n<tbody>\n");
    // One row whose name is bold is the one that the table recommends.
    let bold = body.iter().filter(|row| bold_name(row).is_some()).count();
    for row in body {
        let recommended = bold_name(row).filter(|_| bold == 1 && body.len() > 1);
        let class = if recommended.is_some() {
            " class=\"preferred\""
        } else {
            ""
        };
        html.tag(&format!("  <tr{class}>"));
        for (at, cell) in cells(row).enumerate() {
            if at > 0 {
                let column = columns.get(at).map_or("", String::as_str);
                html.tag(&format!("<td data-label=\"{column}\">"));
                inline(html, cell, place)?;
                html.tag("</td>");
                continue;
            }
            html.tag("<th scope=\"row\">");
            match recommended {
                Some((name, note)) => {
                    inline(html, name, place)?;
                    if !words_of(note).trim().is_empty() {
                        html.tag("<small>");
                        inline(html, note, place)?;
                        html.tag("</small>");
                    }
                }
                None => inline(html, cell, place)?,
            }
            html.tag("</th>");
        }
        html.tag("</tr>\n");
        html.fits()?;
    }
    html.tag("</tbody>\n</table></div>\n");
    Ok(())
}

fn cells<'a, 'n>(row: &'a Node<'n>) -> impl Iterator<Item = &'a [Node<'n>]> {
    let cells: &[Node<'n>] = match row {
        Node::In(_, cells) => cells,
        _ => &[],
    };
    cells.iter().map(|cell| match cell {
        Node::In(_, inside) => &inside[..],
        _ => &[],
    })
}

/// The bold words that a row's first cell begins with, and what follows them there.
fn bold_name<'a, 'n>(row: &'a Node<'n>) -> Option<(&'a [Node<'n>], &'a [Node<'n>])> {
    match cells(row).next()? {
        [Node::In(Tag::Strong, name), note @ ..] => Some((name, note)),
        _ => None,
    }
}

fn inline(html: &mut Html, nodes: &[Node<'_>], place: &Place<'_>) -> Result<()> {
    for node in nodes {
        match node {
            Node::Text(text) => cited(html, text, place),
            Node::Code(code) => {
                html.tag("<code>");
                html.say(code);
                html.tag("</code>");
            }
            Node::Space => html.say("\n"),
            Node::Break => html.tag("<br>"),
            // Its state stands beside the item.
            Node::Task(_) => {}
            Node::Rule => html.tag("<hr>"),
            Node::In(Tag::Emphasis, inside) => within(html, "em", inside, place)?,
            Node::In(Tag::Strong, inside) => within(html, "strong", inside, place)?,
            Node::In(Tag::Strikethrough, inside) => within(html, "s", inside, place)?,
            // A picture of another server would tell it who reads the page.
            Node::In(
                Tag::Link {
                    dest_url, title, ..
                }
                | Tag::Image {
                    dest_url, title, ..
                },
                inside,
            ) => link(html, dest_url, title, inside, place)?,
            Node::In(tag, _) if is_block(tag) => block(html, node, place)?,
            Node::In(_, inside) => inline(html, inside, place)?,
        }
        html.fits()?;
    }
    Ok(())
}

fn is_block(tag: &Tag<'_>) -> bool {
    matches!(
        tag,
        Tag::Paragraph
            | Tag::HtmlBlock
            | Tag::Heading { .. }
            | Tag::BlockQuote(_)
            | Tag::CodeBlock(_)
            | Tag::List(_)
            | Tag::Table(_)
    )
}

fn within(html: &mut Html, name: &str, inside: &[Node<'_>], place: &Place<'_>) -> Result<()> {
    html.tag(&format!("<{name}>"));
    inline(html, inside, place)?;
    html.tag(&format!("</{name}>"));
    Ok(())
}

fn link(
    html: &mut Html,
    address: &str,
    title: &str,
    inside: &[Node<'_>],
    place: &Place<'_>,
) -> Result<()> {
    let to_section = address
        .strip_prefix('#')
        .is_some_and(|id| place.ids.iter().any(|one| one == id));
    let safe = leads_somewhere_safe(address);
    if to_section {
        html.tag(&format!("<a href=\"{}\">", escaped(address)));
    } else if safe {
        html.tag(&format!(
            "<a href=\"{}\" target=\"_blank\" rel=\"noopener noreferrer\">",
            escaped(address)
        ));
    }
    if words_of(inside).trim().is_empty() {
        html.say(address);
    } else {
        inline(html, inside, place)?;
    }
    if to_section || safe {
        html.tag("</a>");
        html.seen(address);
    } else if words_of(inside) != address {
        html.say(&format!(" ({address})"));
    }
    if !title.is_empty() {
        html.say(&format!(" ({title})"));
    }
    Ok(())
}

/// Text in which `[1]` leads to the first source.
fn cited(html: &mut Html, text: &str, place: &Place<'_>) {
    let mut rest = text;
    while let Some(at) = rest.find('[') {
        let (before, from) = rest.split_at(at);
        html.say(before);
        // Only the digits are looked at, so that many brackets are not read again and again.
        let after = from[1..].trim_start_matches(|c: char| c.is_ascii_digit());
        let number = &from[1..from.len() - after.len()];
        let is_number = after.starts_with(']') && !number.starts_with('0');
        let source = is_number.then(|| number.parse::<usize>().ok()).flatten();
        let source = source.and_then(|at| Some((number, place.sources.get(at.checked_sub(1)?)?)));
        if let Some((number, source)) = source {
            let label = escaped(&format!("[{number}] {}", source.text));
            html.tag(&format!(
                "<a href=\"#source-{number}\" aria-label=\"{label}\">"
            ));
            html.say(&format!("[{number}]"));
            html.tag("</a>");
            rest = &from[number.len() + 2..];
        } else {
            html.say("[");
            rest = &from[1..];
        }
    }
    html.say(rest);
}

/// The words of `nodes` without their form.
fn words_of(nodes: &[Node<'_>]) -> String {
    let mut words = String::new();
    for node in nodes {
        match node {
            Node::Text(text) | Node::Code(text) => words.push_str(text),
            Node::Space | Node::Break => words.push(' '),
            Node::In(_, inside) => words.push_str(&words_of(inside)),
            Node::Rule | Node::Task(_) => {}
        }
    }
    words
}
