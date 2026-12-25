//! Reports and plans: the model gives the facts and Markdown, and this library writes the page.
//!
//! Script, style and frame are always the ones here, so nothing of the model's can add to them. A page
//! carries what it was made from in a comment, which `read` finds and `update` changes. Others only get
//! what `shown` writes: the page built anew, without that comment.

mod chart;
mod code;
mod diagram;
mod html;
mod icons;
mod markdown;
mod page;

use jarvis_contracts::{CHOICES, Json, LIMITS, TEXTS, words};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest as _, Sha256};

/// The only script a page has. The servers let it run by its hash, in `contracts/pages.json`.
pub const SCRIPT: &str = include_str!("script.js");
pub const STYLE: &str = include_str!("style.css");

const LIMIT: Json = LIMITS.at("report");
const LARGEST_PAGE: usize = LIMITS.at("artifact").at("bytes").whole();
const ICONS: [&str; 12] = CHOICES.at("section_icon").names();
const COMMENT: &str = "\n<!-- jarvis-report ";
const COMMENT_END: &str = " -->\n";
const TOOLS: [&str; 4] = [
    "report_create",
    "report_read",
    "report_show",
    "report_update",
];

/// Why there is no page, in a sentence for the model.
#[derive(Debug, PartialEq, Eq)]
pub struct Wrong(pub String);

const NOT_BUILT: &str = "This page is not a report or plan as Jarvis built it.";

impl Wrong {
    fn new(why: impl Into<String>) -> Self {
        Self(why.into())
    }

    /// Whether the page is one that somebody else wrote, or changed.
    pub fn is_not_built(&self) -> bool {
        self.0 == NOT_BUILT
    }
}

type Result<T> = std::result::Result<T, Wrong>;

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    Report,
    Plan,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Report {
    pub kind: Kind,
    pub title: String,
    /// How sure a report is, or how far a plan has come, in a few words.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub status: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub facts: Vec<Fact>,
    pub sections: Vec<Section>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub sources: Vec<Source>,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Fact {
    pub label: String,
    pub value: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Section {
    pub name: String,
    pub icon: String,
    /// Markdown.
    pub content: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Source {
    pub text: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub url: String,
}

/// What to change. What is left out stays as it is.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Changes {
    title: Option<String>,
    status: Option<String>,
    facts: Option<Vec<Fact>>,
    /// Each replaces the section of its name or is added at the end. Without content it goes.
    sections: Vec<Change>,
    sources: Option<Vec<Source>>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Change {
    name: String,
    icon: Option<String>,
    content: String,
}

/// Writes the page of `report`.
pub fn create(report: Report) -> Result<String> {
    let report = checked(report)?;
    let page = page::written(&report)?;
    let source = harmless(&json!(report).to_string());
    if source.len() > LIMIT.at("all_bytes").whole() {
        return Err(too_long(
            "The report",
            LIMIT.at("all_bytes").whole(),
            "bytes",
        ));
    }
    let digest = digest(&page, &source);
    let comment = format!("{COMMENT}{{\"digest\":\"{digest}\",\"report\":{source}}}{COMMENT_END}");
    if page.len() + comment.len() > LARGEST_PAGE {
        return Err(page_too_large());
    }
    Ok(page + &comment)
}

/// Returns what a page of `create` was made from, unless somebody edited the page since. A forged page
/// gives fields that `create` takes, too.
pub fn read(page: &str) -> Result<Report> {
    #[derive(Deserialize)]
    struct Kept<'a> {
        digest: String,
        #[serde(borrow)]
        report: &'a serde_json::value::RawValue,
    }
    let not_ours = || Wrong::new(NOT_BUILT);
    let (before, kept) = page.rsplit_once(COMMENT).ok_or_else(not_ours)?;
    let kept = kept.strip_suffix(COMMENT_END).ok_or_else(not_ours)?;
    let kept: Kept<'_> = serde_json::from_str(kept).map_err(|_| not_ours())?;
    let source = kept.report.get();
    if kept.digest != digest(before, source) {
        return Err(not_ours());
    }
    let report = serde_json::from_str(source).map_err(|_| not_ours())?;
    checked(report).map_err(|_| not_ours())
}

/// The page as others get it, built anew from what `page` was made from and without that. So nothing in
/// the file itself is trusted, and nothing leaves that the page does not show.
pub fn shown(page: &str) -> Result<String> {
    page::written(&read(page)?)
}

/// Any page without what a report in it was made from. One that somebody edited since keeps the edits.
pub fn without_source(page: String) -> String {
    let Some((before, kept)) = page.rsplit_once(COMMENT) else {
        return page;
    };
    match shown(&page) {
        Ok(page) => page,
        Err(_) => match kept.split_once(COMMENT_END.trim_end()) {
            Some((_, after)) => format!("{before}{after}"),
            None => before.to_owned(), // a browser shows nothing after it either
        },
    }
}

/// Writes a page of `create` again with `changes` in it.
pub fn update(page: &str, changes: Changes) -> Result<String> {
    let mut report = read(page)?;
    if let Some(title) = changes.title {
        report.title = title;
    }
    if let Some(status) = changes.status {
        report.status = status;
    }
    if let Some(facts) = changes.facts {
        report.facts = facts;
    }
    if let Some(sources) = changes.sources {
        report.sources = sources;
    }
    for Change {
        name,
        icon,
        content,
    } in changes.sections
    {
        let name = line(&name);
        let at = report.sections.iter().position(|one| one.name == name);
        match at {
            Some(at) if content.trim().is_empty() => {
                report.sections.remove(at);
            }
            Some(at) => {
                let section = &mut report.sections[at];
                section.content = content;
                if let Some(icon) = icon {
                    section.icon = icon;
                }
            }
            None if content.trim().is_empty() => {
                return Err(Wrong::new(format!("There is no section named {name:?}.")));
            }
            None => {
                let icon = icon.ok_or_else(|| {
                    Wrong::new(format!("The new section {name:?} needs an icon."))
                })?;
                report.sections.push(Section {
                    name,
                    icon,
                    content,
                });
            }
        }
    }
    create(report)
}

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// One call of `jarvis-tools`: `done`, or `failed` with a sentence for the model. None: not one of ours.
pub fn call(name: &str, args: Value) -> Option<Value> {
    #[derive(Deserialize)]
    struct Read {
        page: String,
    }
    #[derive(Deserialize)]
    struct Update {
        page: String,
        changes: Value,
    }
    let done = match name {
        "report_create" => within(args)
            .and_then(form)
            .and_then(create)
            .map(|page| json!({"page": page})),
        "report_read" => form::<Read>(args)
            .and_then(|args| read(&args.page))
            .map(|report| json!({"report": report})),
        // A page of somebody else is an answer here, not a failure.
        "report_show" => form::<Read>(args).map(|args| json!({"page": shown(&args.page).ok()})),
        "report_update" => form::<Update>(args)
            .and_then(|args| update(&args.page, form(within(args.changes)?)?))
            .map(|page| json!({"page": page})),
        _ => return None,
    };
    Some(match done {
        Ok(done) => json!({"done": done}),
        // Python says what to do instead, as it knows the names of the tools.
        Err(Wrong(text)) => {
            let kind = if text == NOT_BUILT {
                "not_built"
            } else {
                "operation"
            };
            json!({"failed": {"kind": kind, "text": text}})
        }
    })
}

/// Fields that are not longer than any report, as `jarvis_host/reports.py` measures them. Looked at before
/// anything is made of them.
fn within(fields: Value) -> Result<Value> {
    let most = LIMIT.at("all_bytes").whole();
    if fields.to_string().len() > most {
        let words = TEXTS.at("artifact_tools").at("report_size").words();
        return Err(Wrong::new(words.replace("{limit}", &most.to_string())));
    }
    Ok(fields)
}

/// Its message names only fields: never what they hold. A list is no form, though serde takes one.
pub fn form<T: serde::de::DeserializeOwned>(value: Value) -> Result<T> {
    let form = if value.is_object() {
        serde_json::from_value(value).ok()
    } else {
        None
    };
    form.ok_or_else(|| Wrong::new("The fields of the report do not have the form of the tool."))
}

fn checked(report: Report) -> Result<Report> {
    let one = |text: &str, what: &str, most: &str| -> Result<String> {
        let text = line(text);
        let most = LIMIT.at(most).whole();
        match text.chars().count() {
            0 => Err(Wrong::new(format!("{what} is empty."))),
            count if count > most => Err(too_long(what, most, "characters")),
            _ => Ok(text),
        }
    };
    let many = |count: usize, what: &str| -> Result<()> {
        let most = LIMIT.at(what).whole();
        if count > most {
            return Err(Wrong::new(format!("Use at most {most} {what}.")));
        }
        Ok(())
    };
    if report.sections.is_empty() {
        return Err(Wrong::new("Give at least one section."));
    }
    many(report.sections.len(), "sections")?;
    many(report.facts.len(), "facts")?;
    many(report.sources.len(), "sources")?;
    let mut sections: Vec<Section> = Vec::new();
    for Section {
        name,
        icon,
        content,
    } in report.sections
    {
        let name = one(&name, "The name of a section", "heading_characters")?;
        if !ICONS.contains(&&*icon) {
            let icons = ICONS.join(", ");
            return Err(Wrong::new(format!(
                "The icon of {name:?} must be one of: {icons}."
            )));
        }
        // Its name is what an update finds it by.
        if sections.iter().any(|other| other.name == name) {
            return Err(Wrong::new(format!("Two sections are named {name:?}.")));
        }
        let content = plain(&content).trim().to_owned();
        let most = LIMIT.at("section_characters").whole();
        if content.is_empty() {
            return Err(Wrong::new(format!("The section {name:?} is empty.")));
        }
        if content.chars().count() > most {
            return Err(too_long(
                &format!("The section {name:?}"),
                most,
                "characters",
            ));
        }
        sections.push(Section {
            name,
            icon,
            content,
        });
    }
    let facts = report.facts.iter().map(|fact| {
        Ok(Fact {
            label: one(&fact.label, "The label of a fact", "fact_characters")?,
            value: one(&fact.value, "The value of a fact", "fact_characters")?,
        })
    });
    let sources = report.sources.iter().map(|source| {
        let text = one(&source.text, "The text of a source", "source_characters")?;
        let url = line(&source.url);
        if url.chars().count() > LIMIT.at("source_characters").whole() {
            let most = LIMIT.at("source_characters").whole();
            return Err(too_long("The address of a source", most, "characters"));
        }
        Ok(Source { text, url })
    });
    Ok(Report {
        kind: report.kind,
        title: one(&report.title, "The title", "title_characters")?,
        status: match line(&report.status) {
            status if status.is_empty() => status,
            status => one(&status, "The status", "status_characters")?,
        },
        facts: facts.collect::<Result<_>>()?,
        sections,
        sources: sources.collect::<Result<_>>()?,
    })
}

fn too_long(what: &str, most: usize, of: &str) -> Wrong {
    Wrong::new(format!("{what} is longer than {most} {of}."))
}

fn page_too_large() -> Wrong {
    too_long("The page", LARGEST_PAGE, "bytes")
}

/// Text without control characters, which HTML may not hold, but with its lines.
fn plain(text: &str) -> String {
    let text = text.replace("\r\n", "\n");
    let kept = |c: &char| matches!(c, '\n' | '\t') || !c.is_control();
    text.chars().filter(kept).collect()
}

fn line(text: &str) -> String {
    let kept = |c: &char| c.is_whitespace() || !c.is_control();
    let text: String = text.chars().filter(kept).collect();
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// JSON that no comment, element or entity can begin or end in.
fn harmless(json: &str) -> String {
    // These stand only inside strings, where JSON may write them by number.
    let mut safe = String::with_capacity(json.len());
    let mut in_string = false;
    let mut escaped = false;
    for c in json.chars() {
        match c {
            '<' | '>' | '&' | '-' if in_string => {
                safe.push_str(&format!("\\u{:04x}", u32::from(c)));
            }
            _ => safe.push(c),
        }
        match c {
            _ if escaped => escaped = false,
            '\\' => escaped = true,
            '"' => in_string = !in_string,
            _ => {}
        }
    }
    safe
}

fn digest(page: &str, source: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(page);
    digest.update(source);
    words::hex(&digest.finalize())
}
