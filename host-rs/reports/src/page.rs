//! The page around the sections: its head, the side bar and the end.

use std::collections::HashSet;

use crate::{
    Kind, Report, Result, SCRIPT, STYLE, Source,
    html::{Html, escaped, leads_somewhere_safe},
    icons::{self, BOOK, CLOSE, MENU, MOON, SUN},
    markdown::{Place, render},
};

/// The grain of paper behind the page.
const PAPER: &str = "<svg class=\"paper\" aria-hidden=\"true\" focusable=\"false\"><defs>\
<filter id=\"grain\" x=\"0\" y=\"0\" width=\"100%\" height=\"100%\" color-interpolation-filters=\"sRGB\">\
<feTurbulence type=\"fractalNoise\" baseFrequency=\".72\" numOctaves=\"3\" stitchTiles=\"stitch\"></feTurbulence>\
<feColorMatrix type=\"saturate\" values=\"0\"></feColorMatrix></filter>\
<pattern id=\"paper\" width=\"160\" height=\"160\" patternUnits=\"userSpaceOnUse\">\
<rect width=\"160\" height=\"160\" filter=\"url(#grain)\"></rect></pattern></defs>\
<rect width=\"100%\" height=\"100%\" fill=\"url(#paper)\"></rect></svg>";

/// The names that the frame and its script use already.
const TAKEN: [&str; 11] = [
    "top", "grain", "paper", "theme", "menu", "sheet", "close", "sections", "index", "content",
    "title",
];

struct Words {
    label: &'static str,
    long: &'static str,
    status: &'static str,
}

fn words(kind: Kind) -> Words {
    match kind {
        Kind::Report => Words {
            label: "Report",
            long: "Research report",
            status: "Confidence",
        },
        Kind::Plan => Words {
            label: "Plan",
            long: "Implementation plan",
            status: "Status",
        },
    }
}

pub fn written(report: &Report) -> Result<String> {
    let Words {
        label,
        long,
        status,
    } = words(report.kind);
    let title = escaped(&report.title);
    let direction = if right_to_left(&report.title) {
        " dir=\"rtl\""
    } else {
        ""
    };
    let ids = ids(report);
    let mut entries = String::new();
    for (section, id) in report.sections.iter().zip(&ids) {
        let icon = icons::section(&section.icon).map_or_else(String::new, |icon| icon.drawn(17));
        let name = escaped(&section.name);
        entries.push_str(&format!("  <li><a href=\"#{id}\">{icon}{name}</a></li>\n"));
    }
    let own_sources = !report.sources.is_empty() && !has_place_for_sources(report);
    if own_sources {
        let icon = icons::section("sources").map_or_else(String::new, |icon| icon.drawn(17));
        entries.push_str(&format!(
            "  <li><a href=\"#all-sources\">{icon}Sources</a></li>\n"
        ));
    }
    let (book, moon, sun) = (BOOK.drawn(22), MOON.drawn(17), SUN.drawn(17));
    let (menu, close) = (MENU.drawn(17), CLOSE.drawn(17));
    let text = format!(
        "<!doctype html>
<html lang=\"en\">
<head>
<meta charset=\"utf-8\">
<meta name=\"color-scheme\" content=\"light dark\">
<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">
<title>{title} · {long}</title>
<style>
{STYLE}</style>
</head>
<body id=\"top\">
{PAPER}<a class=\"skip\" href=\"#content\">Skip to content</a>
<aside>
<header><span class=\"brand\">{book}Jarvis <span class=\"label\">{label}</span></span>
  <button hidden=\"\" id=\"theme\" aria-label=\"Dark theme\" aria-pressed=\"false\">{moon}{sun}</button>
  <button hidden=\"\" id=\"menu\" aria-expanded=\"false\" aria-controls=\"sections\" aria-haspopup=\"dialog\">{menu} Sections</button>
</header><dialog id=\"sheet\" aria-label=\"Sections\">
  <button id=\"close\" aria-label=\"Close sections\">{close}</button></dialog>
<nav id=\"sections\" aria-label=\"Sections\"{direction}><strong>{title}</strong><span class=\"label\" id=\"index\">Contents</span><progress hidden=\"\" aria-label=\"Section progress\"></progress>
<ol>
{entries}</ol>
</nav>
</aside>
<main id=\"content\" tabindex=\"-1\" data-kind=\"{long}\"{direction}>
"
    );
    let mut html = Html {
        text,
        shown: String::new(),
    };
    for (at, (section, id)) in report.sections.iter().zip(&ids).enumerate() {
        let first = at == 0;
        let labelled = if first {
            " aria-labelledby=\"title\""
        } else {
            ""
        };
        let class = &section.icon;
        html.tag(&format!(
            "\n<section tabindex=\"-1\" id=\"{id}\" class=\"{class}\"{labelled}>\n"
        ));
        if first {
            html.tag(&format!("  <h1 id=\"title\">{title}</h1>\n"));
            facts(&mut html, report, status);
        }
        html.tag("  <h2>");
        html.say(&section.name);
        html.tag("</h2>\n");
        let place = Place {
            first,
            kind: report.kind,
            name: &section.name,
            sources: &report.sources,
            ids: &ids,
        };
        render(&mut html, &section.content, &place)?;
        if section.icon == "sources" && is_last_place_for_sources(report, at) {
            sources(&mut html, &report.sources);
        }
        html.tag("</section>\n");
        html.fits()?;
    }
    if own_sources {
        html.tag("\n<section tabindex=\"-1\" id=\"all-sources\" class=\"sources\">\n  <h2>Sources</h2>\n");
        sources(&mut html, &report.sources);
        html.tag("</section>\n");
    }
    let end = format!(
        "<footer>Jarvis / {long} <a href=\"#top\">Back to top</a>
</footer>
</main>
<script>{SCRIPT}</script>
</body>
</html>"
    );
    html.text.push_str(&end);
    html.fits()?;
    Ok(html.text)
}

fn facts(html: &mut Html, report: &Report, status: &str) {
    if report.status.is_empty() && report.facts.is_empty() {
        return;
    }
    html.tag("<dl class=\"meta\">\n");
    // A plan's status comes first and a report's confidence last, as in the design.
    let badge = |html: &mut Html| {
        if !report.status.is_empty() {
            html.tag("  <div class=\"status\"><dt>");
            html.say(status);
            html.tag("</dt><dd><span class=\"badge\">");
            html.say(&report.status);
            html.tag("</span></dd></div>\n");
        }
    };
    if report.kind == Kind::Plan {
        badge(html);
    }
    for fact in &report.facts {
        html.tag("  <div><dt>");
        html.say(&fact.label);
        html.tag("</dt><dd>");
        html.say(&fact.value);
        html.tag("</dd></div>\n");
    }
    if report.kind == Kind::Report {
        badge(html);
    }
    html.tag("</dl>\n");
}

fn has_place_for_sources(report: &Report) -> bool {
    report.sections.iter().any(|one| one.icon == "sources")
}

fn is_last_place_for_sources(report: &Report, at: usize) -> bool {
    !report.sections[at + 1..]
        .iter()
        .any(|one| one.icon == "sources")
}

fn sources(html: &mut Html, sources: &[Source]) {
    if sources.is_empty() {
        return;
    }
    html.tag("<ol>\n");
    for (at, Source { text, url }) in sources.iter().enumerate() {
        html.tag(&format!("  <li tabindex=\"-1\" id=\"source-{}\">", at + 1));
        if leads_somewhere_safe(url) {
            html.tag(&format!(
                "<a href=\"{}\" target=\"_blank\" rel=\"noopener noreferrer\">",
                escaped(url)
            ));
            html.say(text);
            html.tag("</a>");
        } else {
            html.say(text);
            if !url.is_empty() {
                html.say(&format!(" ({url})"));
            }
        }
        html.tag("</li>\n");
    }
    html.tag("</ol>\n");
}

/// A name for each section that an address can hold, each once on the page.
fn ids(report: &Report) -> Vec<String> {
    let mut taken: HashSet<String> = TAKEN.iter().map(|&name| name.to_owned()).collect();
    taken.insert("all-sources".into());
    taken.extend((1..=report.sources.len()).map(|number| format!("source-{number}")));
    let mut ids = Vec::new();
    for (at, section) in report.sections.iter().enumerate() {
        let mut id = slug(&section.name);
        if id.is_empty() {
            id = format!("section-{}", at + 1);
        }
        let mut free = id.clone();
        let mut number = 2;
        while !taken.insert(free.clone()) {
            free = format!("{id}-{number}");
            number += 1;
        }
        ids.push(free);
    }
    ids
}

fn slug(name: &str) -> String {
    let lower = name.to_lowercase();
    let words = lower.split(|c: char| !c.is_ascii_alphanumeric());
    let words: Vec<_> = words.filter(|word| !word.is_empty()).collect();
    words.join("-")
}

/// Whether the first letter of `text` is one that is written from the right: Hebrew or Arabic.
fn right_to_left(text: &str) -> bool {
    let letter = text.chars().find(|c| c.is_alphabetic());
    letter.is_some_and(|c| matches!(c, '\u{590}'..='\u{8ff}' | '\u{fb1d}'..='\u{feff}'))
}
