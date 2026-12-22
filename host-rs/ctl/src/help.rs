//! The help pages, laid out as Python's `argparse` does it.

use std::{env, iter};

use crate::{
    line::{Argument, Command, LINE, Line, Takes},
    wrap::wrapped,
};

/// The widest page of `jarvisctl` and of its commands.
const WIDEST: usize = 80;
/// How wide a command's name is in the list of commands.
const NAME: usize = 15;
/// The narrowest a text gets.
const NARROWEST: usize = 11;

/// A row of the lists below a page's description.
struct Row {
    indent: usize,
    what: String,
    help: String,
}

struct Page {
    name: String,
    width: usize,
    /// The furthest right the help of an argument starts.
    column: usize,
}

/// How many columns a page may take: `COLUMNS`, else the terminal's, else 80.
pub fn columns() -> usize {
    let given = env::var("COLUMNS").ok();
    let given = given.and_then(|columns| columns.trim().parse().ok());
    let given = given.filter(|&columns| columns > 0);
    given.unwrap_or_else(|| {
        let size = rustix::termios::tcgetwinsize(std::io::stdout());
        let columns = size.map_or(0, |size| size.ws_col.into());
        if columns == 0 { WIDEST } else { columns }
    })
}

/// The page of `jarvisctl` itself, with every command.
pub fn all(columns: usize) -> String {
    let page = Page::new("jarvisctl", columns.min(WIDEST), 30);
    let options: Vec<_> = LINE.arguments.iter().chain([&LINE.agent]).collect();
    page.laid_out(
        page.usage(Some(&LINE.usage), &options, None),
        &LINE.description,
        page.lists(&options, None),
        &commands(&LINE),
    )
}

/// The page of a command.
pub fn of_command(name: &str, command: &Command, columns: usize) -> String {
    let page = Page::new(&format!("jarvisctl {name}"), columns.min(WIDEST), 30);
    let arguments: Vec<_> = iter::once(&LINE.agent).chain(&command.arguments).collect();
    let mut says = String::new();
    let mut letters = command.summary.chars();
    says.extend(letters.next().into_iter().flat_map(char::to_uppercase));
    says += letters.as_str();
    says.push('.');
    if let Some(details) = &command.details {
        says = format!("{says} {details}");
    }
    page.laid_out(
        page.usage(command.usage.as_deref(), &arguments, Some(command)),
        &page.filled(&says),
        page.lists(&arguments, Some(command)),
        "",
    )
}

/// The page of an action of a command that has some.
pub fn of_action(name: &str, action: &Command, columns: usize) -> String {
    let page = Page::new(&format!("jarvisctl {name}"), columns.saturating_sub(2), 24);
    let arguments: Vec<_> = action.arguments.iter().collect();
    page.laid_out(
        page.usage(None, &arguments, None),
        "",
        page.lists(&arguments, None),
        "",
    )
}

/// The list of commands by group.
fn commands(line: &Line) -> String {
    let mut lines = vec!["commands:".to_owned()];
    for group in &line.groups {
        lines.push(format!("  {}", group.title));
        let each = group.commands.iter();
        lines.extend(each.map(|(name, one)| format!("    {name:NAME$} {}", one.summary)));
        lines.push(String::new());
    }
    lines.extend(line.closing.iter().cloned());
    lines.join("\n")
}

impl Page {
    fn new(name: &str, width: usize, column: usize) -> Self {
        Self {
            name: name.to_owned(),
            width,
            column: column.min(width.saturating_sub(20).max(4)),
        }
    }

    fn filled(&self, text: &str) -> String {
        wrapped(text, self.width.max(NARROWEST)).join("\n")
    }

    fn laid_out(&self, usage: String, says: &str, lists: String, closing: &str) -> String {
        let mut page = format!("usage: {usage}\n\n");
        if !says.is_empty() {
            page = format!("{page}{says}\n\n");
        }
        page += &lists;
        page += closing;
        format!("{}\n", page.trim_end_matches('\n'))
    }

    /// The first line, or the lines, of a page: how the command is written.
    fn usage(&self, fixed: Option<&str>, all: &[&Argument], command: Option<&Command>) -> String {
        if let Some(fixed) = fixed {
            return fixed.to_owned();
        }
        let (mut options, mut places) = (vec!["[-h]".to_owned()], Vec::new());
        let all: Vec<_> = all.iter().filter(|one| !one.hidden).collect();
        let mut done = Vec::new();
        for one in &all {
            if one.options.is_empty() {
                places.push(one.value());
                continue;
            }
            let Some(group) = one.one_of else {
                let written = one.written(&one.options[0]);
                let must = one.required;
                options.push(if must {
                    written
                } else {
                    format!("[{written}]")
                });
                continue;
            };
            if done.contains(&group) {
                continue;
            }
            done.push(group);
            let either = all.iter().filter(|one| one.one_of == Some(group));
            let either: Vec<_> = either.map(|one| one.written(&one.options[0])).collect();
            let last = either.len() - 1;
            options.extend(either.iter().enumerate().map(|(at, one)| {
                let open = if at == 0 { "[" } else { "" };
                let close = if at == last { "]" } else { " |" };
                format!("{open}{one}{close}")
            }));
        }
        if let Some(actions) = command.and_then(|command| command.actions.as_ref()) {
            places.push(format!("{} ...", actions.shown));
        }
        self.in_lines(&options, &places)
    }

    fn in_lines(&self, options: &[String], places: &[String]) -> String {
        const PREFIX: usize = "usage: ".len();
        let name = &self.name;
        let one = iter::once(name).chain(options).chain(places);
        let one = one.map(String::as_str).collect::<Vec<_>>().join(" ");
        if PREFIX + one.len() <= self.width {
            return one;
        }
        let filled = |parts: &[String], indent: usize, first: usize| {
            let mut lines = Vec::new();
            let (mut line, mut long) = (Vec::new(), first);
            for part in parts {
                if long + 1 + part.len() > self.width && !line.is_empty() {
                    lines.push(format!("{:indent$}{}", "", line.join(" ")));
                    line.clear();
                    long = indent - 1;
                }
                line.push(part.as_str());
                long += part.len() + 1;
            }
            if !line.is_empty() {
                lines.push(format!("{:indent$}{}", "", line.join(" ")));
            }
            lines
        };
        // Python compares with three quarters of the width.
        if 4 * (PREFIX + name.len()) <= 3 * self.width {
            let indent = PREFIX + name.len() + 1;
            let parts: Vec<_> = iter::once(name).chain(options).cloned().collect();
            let mut lines = filled(&parts, indent, PREFIX - 1);
            lines[0].drain(..indent);
            lines.extend(filled(places, indent, indent - 1));
            return lines.join("\n");
        }
        let all: Vec<_> = options.iter().chain(places).cloned().collect();
        let mut lines = filled(&all, PREFIX, PREFIX - 1);
        if lines.len() > 1 {
            lines = filled(options, PREFIX, PREFIX - 1);
            lines.extend(filled(places, PREFIX, PREFIX - 1));
        }
        lines.insert(0, name.clone());
        lines.join("\n")
    }

    /// What the arguments are for: first those known by their place, then the options.
    fn lists(&self, all: &[&Argument], command: Option<&Command>) -> String {
        let row = |one: &Argument| {
            let long = one.options.iter();
            let what = if one.options.is_empty() {
                one.metavar()
            } else if one.takes.is_none() {
                one.options.join(", ")
            } else {
                let mut names: Vec<_> = long.cloned().collect();
                if let Some(last) = names.last_mut() {
                    *last = one.written(last);
                }
                names.join(", ")
            };
            let help = one.help.clone();
            Row {
                indent: 2,
                what,
                help,
            }
        };
        let shown = all.iter().filter(|one| !one.hidden);
        let (options, places): (Vec<&Argument>, _) = shown.partition(|one| !one.options.is_empty());
        let mut places: Vec<_> = places.into_iter().map(row).collect();
        if let Some(actions) = command.and_then(|command| command.actions.as_ref()) {
            places.push(Row {
                indent: 2,
                what: actions.shown.clone(),
                help: actions.help.clone(),
            });
            places.extend(actions.of.iter().map(|(name, action)| Row {
                indent: 4,
                what: name.clone(),
                help: action.summary.clone(),
            }));
        }
        let help = "show this help message and exit".to_owned();
        let mut rows = vec![Row {
            indent: 2,
            what: "-h, --help".into(),
            help,
        }];
        rows.extend(options.into_iter().map(row));
        let widest = places.iter().chain(&rows);
        let widest = widest.map(|row| row.what.len() + row.indent).max();
        let column = (widest.unwrap_or(0) + 2).min(self.column);
        let list = |heading: &str, rows: &[Row]| {
            if rows.is_empty() {
                return String::new();
            }
            let rows = rows.iter().map(|row| self.row(row, column));
            format!("{heading}:\n{}\n", rows.collect::<String>())
        };
        list("positional arguments", &places) + &list("options", &rows)
    }

    fn row(&self, row: &Row, column: usize) -> String {
        let Row { indent, what, help } = row;
        if help.is_empty() {
            return format!("{:indent$}{what}\n", "");
        }
        let lines = wrapped(help, self.width.saturating_sub(column).max(NARROWEST));
        let room = column.saturating_sub(indent + 2);
        let mut text = if what.len() <= room {
            format!("{:indent$}{what:room$}  {}\n", "", lines[0])
        } else {
            format!("{:indent$}{what}\n{:column$}{}\n", "", "", lines[0])
        };
        for line in &lines[1..] {
            text += &format!("{:column$}{line}\n", "");
        }
        text
    }
}

impl Argument {
    /// What its value is called.
    fn metavar(&self) -> String {
        if let Some(shown) = &self.shown {
            return shown.clone();
        }
        if !self.choices.is_empty() {
            return format!("{{{}}}", self.choices.join(","));
        }
        match self.options.first() {
            None => self.name.clone(),
            Some(option) => {
                let name = self.to.as_deref().unwrap_or(option.trim_start_matches('-'));
                name.replace('-', "_").to_uppercase()
            }
        }
    }

    /// Its value as the usage shows it.
    fn value(&self) -> String {
        let name = self.metavar();
        match self.takes {
            Some(Takes::Optional) => format!("[{name}]"),
            Some(Takes::Any) => format!("[{name} ...]"),
            _ => name,
        }
    }

    /// The option with the value it takes.
    fn written(&self, option: &str) -> String {
        match self.takes {
            None => option.to_owned(),
            Some(_) => format!("{option} {}", self.value()),
        }
    }
}
