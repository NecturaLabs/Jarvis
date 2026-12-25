//! Pages built from what a model may write, however hostile or odd.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{collections::HashSet, time::Instant};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_reports::{Report, SCRIPT, STYLE, Wrong, call, create, read, update};
use serde_json::{Value, json};
use sha2::{Digest as _, Sha256};

const SAMPLES: [&str; 4] = [
    include_str!("samples/report.json"),
    include_str!("samples/plan.json"),
    include_str!("samples/charts.json"),
    include_str!("samples/diagrams.json"),
];
const HOSTILE: &[&str] = &[
    "<script>alert(1)</script>",
    "</script><script>alert(1)</script>",
    "</style></title></svg></dl></section></main><script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "<!-- --> <script>1</script>",
    "--> <script>1</script> <!--",
    "--!> <script>1</script>",
    "\n<!-- jarvis-report {\"digest\":\"\",\"report\":{}} -->\n",
    "\" onmouseover=\"alert(1)\" x=\"",
    "' onfocus='alert(1)' autofocus='",
    "[a](javascript:alert(1)) [b](JaVaScRiPt:alert(1)) [c](data:text/html,<script>1</script>)",
    "[a](\"onclick=alert(1)) <javascript:alert(1)>",
    "![a](https://example.org/a.png \"t\\\" onload=\\\"alert(1)\")",
    "![](https://example.org/x?q=1) [](javascript:1)",
    "[x]: javascript:alert(1) \"title words\"\n\n[x] and [y][x]",
    "> [unused]: https://example.org/secret-path 'a secret title'",
    "[one]: https://example.org/first\n[one]: https://example.org/second\n\n[one]",
    "| a | b |\n|---|---|\n| 1 | 2 | beyond | <b onclick=1>x</b> |\n| only |",
    "```\"><script>alert(1)</script>\n<script>alert(2)</script>\n```",
    "```python \"onclick=1\n'unclosed <b>\n```",
    "```figures\n<b>x</b>: <script>1</script>\n```",
    "```figures\nno value here\n```",
    "```chart\n{\"type\":\"bar\",\"title\":\"<script>\",\"unit\":\"</svg>\",\"labels\":[\"\\\" onload=\\\"1\"],\"series\":[{\"name\":\"<b>\",\"values\":[1]}]}\n```",
    "```chart\n{\"type\":\"bar\",\"note\":\"a hidden field\",\"labels\":[\"a\"],\"series\":[{\"values\":[1]}]}\n```",
    "```mermaid\ngraph TD; A-->B\n```",
    "```mermaid\nflowchart TD\nsubgraph g[\"</svg><script>\"]\nA[\"<script>alert(1)</script>\"] -- \"\\\" onload=1\" --> B[a#60;b#62;#quot;]\nend\n```",
    "```mermaid\nsequenceDiagram\nparticipant A as </text><script>\nA->>B: <img src=x onerror=alert(1)>\nNote over A,B: </svg>\n```",
    "<details><summary>x</summary>y</details>\n\n<div style=\"position:fixed\">z</div>",
    "&lt;script&gt; &#60;script&#62; &nbsp;&amp; \\<script\\>",
    "a\u{0}b\u{1b}[31mc\u{202e}d\u{2028}e",
    "### Phase <b>\n- [x] done <script>1</script>\n- [ ] `</code><script>`\n\n### Next\nA note.\n\n- [ ] later\n  - deeper\n  - [ ] deepest",
    "- [x] a task\n\n  with more\n- [ ] another",
    "[1] [2] [0] [01] [99999999999999999999] [1](https://example.org) `[1]`",
    "Setext\n===\n\n***\n\n~~old~~ **new** *or* `code`<br>line<BR/>line",
    "3. three\n7. seven\n\n10) ten",
];

fn report(kind: &str, content: &str) -> Value {
    json!({
        "kind": kind,
        "title": "A title",
        "sections": [{"name": "First", "icon": "summary", "content": content}],
        "sources": [{"text": "A source", "url": "https://example.org/a"}],
    })
}

fn page(given: Value) -> Result<String, Wrong> {
    create(serde_json::from_value(given).unwrap())
}

/// The elements of a page with their attributes, read as a browser does. Script and style are left out.
fn elements(page: &str) -> Vec<(String, Vec<(String, String)>)> {
    let mut found = Vec::new();
    let mut rest = page;
    while let Some(at) = rest.find('<') {
        rest = &rest[at + 1..];
        if let Some(comment) = rest.strip_prefix("!--") {
            // Either of these ends a comment, and so do these two at its start.
            assert!(!comment.starts_with('>') && !comment.starts_with("->"));
            let end = [comment.find("-->"), comment.find("--!>")];
            rest = &comment[end.into_iter().flatten().min().unwrap()..];
            continue;
        }
        if !rest.starts_with(|c: char| c.is_ascii_alphabetic()) {
            continue;
        }
        let end = rest.find([' ', '>', '\n']).unwrap();
        let name = rest[..end].to_owned();
        rest = &rest[end..];
        let mut attributes = Vec::new();
        loop {
            rest = rest.trim_start();
            if let Some(after) = rest.strip_prefix('>') {
                rest = after;
                break;
            }
            let (attribute, after) = rest.split_once("=\"").unwrap();
            let (value, after) = after.split_once('"').unwrap();
            attributes.push((attribute.to_owned(), value.to_owned()));
            rest = after;
        }
        if matches!(&*name, "script" | "style") {
            let (inside, after) = rest.split_once(&format!("</{name}>")).unwrap();
            assert!(inside == SCRIPT || inside.strip_prefix('\n') == Some(STYLE));
            rest = after;
        }
        found.push((name, attributes));
    }
    found
}

fn assert_harmless(page: &str, of: &str) {
    let elements = elements(page);
    let count = |name: &str| elements.iter().filter(|(one, _)| one == name).count();
    assert_eq!(
        (count("script"), count("style"), count("title")),
        (1, 1, 1 + titles(page)),
        "{of:?}"
    );
    assert_eq!(page.matches("<!--").count(), 1, "{of:?}");
    assert_eq!(page.matches("-->").count(), 1, "{of:?}");
    // The servers send each of these tags as a comment, also in the page's own comment.
    let small = page.to_lowercase();
    for tag in ["<link", "<iframe", "<frame", "<object", "<embed"] {
        assert!(!small.contains(tag), "{of:?}: {tag}");
    }
    assert_eq!(small.matches("<meta").count(), METAS.len(), "{of:?}");
    for meta in METAS {
        assert_eq!(page.matches(meta).count(), 1, "{of:?}: {meta}");
    }
    let mut ids = HashSet::new();
    for (name, attributes) in &elements {
        for (attribute, value) in attributes {
            assert!(
                !attribute.starts_with("on") && attribute != "style",
                "{of:?}: {name} {attribute}"
            );
            assert!(
                attribute
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || c == '-'),
                "{of:?}: {attribute:?}"
            );
            match &**attribute {
                "href" => assert!(
                    ["#", "https://", "http://", "mailto:"]
                        .iter()
                        .any(|start| value.starts_with(start)),
                    "{of:?}: {value}"
                ),
                "src" | "srcdoc" | "action" | "formaction" => panic!("{of:?}: {attribute}"),
                "id" => assert!(ids.insert(value.clone()), "{of:?}: two of {value}"),
                _ => {}
            }
        }
        if name == "a"
            && attributes
                .iter()
                .any(|(_, value)| value.starts_with("http"))
        {
            let has = |name: &str, value: &str| {
                attributes
                    .iter()
                    .any(|(one, is)| one == name && is == value)
            };
            assert!(
                has("target", "_blank") && has("rel", "noopener noreferrer"),
                "{of:?}"
            );
        }
    }
}

/// The only ones that a shown document may have: `document.closed` in `contracts/pages.json`.
const METAS: [&str; 3] = [
    r#"<meta charset="utf-8">"#,
    r#"<meta name="viewport" content="width=device-width, initial-scale=1">"#,
    r#"<meta name="color-scheme" content="light dark">"#,
];

/// The titles of marks in drawings.
fn titles(page: &str) -> usize {
    page.matches("<title>").count() - 1
}

/// Every word that the page carries in its comment stands before it too.
fn assert_all_is_shown(page: &str, of: &str) {
    let (before, _) = page.split_once("\n<!-- jarvis-report ").unwrap();
    let (_, body) = before.split_once("<body").unwrap();
    // The colour of code may cut a word in two.
    let mut shown = String::new();
    for (at, part) in body.split("<pre").enumerate() {
        let (code, after) = if at == 0 {
            ("", part)
        } else {
            part.split_once("</pre>").unwrap()
        };
        let mut code = code.replace("</span>", "");
        for class in ["kw", "str", "num", "fn", "type", "attr", "cmt"] {
            code = code.replace(&format!("<span class=\"{class}\">"), "");
        }
        shown.push_str(&code);
        shown.push_str(after);
    }
    let words = |text: &str| -> HashSet<String> {
        text.replace('\u{202e}', "") // nobody sees it, so no page has it
            .split(|c: char| !c.is_alphanumeric())
            .map(str::to_owned)
            .collect()
    };
    let shown = words(&shown);
    let Report {
        title,
        status,
        facts,
        sections,
        sources,
        ..
    } = read(page).unwrap();
    let mut carried = vec![title, status];
    carried.extend(facts.into_iter().flat_map(|one| [one.label, one.value]));
    carried.extend(sources.into_iter().flat_map(|one| [one.text, one.url]));
    for section in sections {
        carried.push(section.name);
        let drawn = body.contains("<figure class=\"chart\">");
        for line in section.content.lines() {
            // Nor is the word that asks for a drawing. The test of charts looks into a chart.
            if ["```figures", "```chart", "```mermaid"].contains(&line)
                || (drawn && line.starts_with("{\"type\""))
            {
                continue;
            }
            // What marks a list or names a character is no word.
            let line =
                line.trim_start_matches(|c: char| c.is_ascii_digit() || " >-.)#".contains(c));
            let line = ["[x]", "[ ]"]
                .iter()
                .fold(line, |line, mark| line.trim_start_matches(mark));
            carried.push(
                line.replace("&nbsp;", " ")
                    .replace("&lt;", " ")
                    .replace("&gt;", " ")
                    .replace("&amp;", " ")
                    .replace("&#60;", " ")
                    .replace("&#62;", " "),
            );
        }
    }
    for text in carried {
        for word in words(&text) {
            assert!(
                shown.contains(&word),
                "{of:?}: {word:?} of {text:?} is not shown"
            );
        }
    }
}

#[test]
fn hostile_content_is_text_wherever_it_stands() {
    for hostile in HOSTILE {
        for kind in ["report", "plan"] {
            let page = page(report(kind, hostile)).unwrap();
            assert_harmless(&page, hostile);
            assert_all_is_shown(&page, hostile);
        }
        let line = |most: usize| {
            hostile
                .replace('\n', " ")
                .trim()
                .chars()
                .take(most)
                .collect::<String>()
        };
        let everywhere = json!({
            "kind": "plan", "title": line(120), "status": line(60),
            "facts": [{"label": line(200), "value": line(200)}],
            "sections": [{"name": line(80), "icon": "phases", "content": hostile},
                         {"name": "Table", "icon": "risks", "content": format!("| {} | b |\n|---|---|\n| 1 | {} |", line(200).replace('|', "/"), line(200).replace('|', "/"))}],
            "sources": [{"text": line(600), "url": line(600)}, {"text": "s", "url": format!("https://example.org/{}", line(500))}],
        });
        let page = page(everywhere).unwrap();
        assert_harmless(&page, hostile);
        assert_all_is_shown(&page, hostile);
    }
}

#[test]
fn a_page_has_our_script_and_style_alone() {
    for sample in SAMPLES {
        let page = page(serde_json::from_str(sample).unwrap()).unwrap();
        assert_eq!(
            page.matches(&format!("<script>{SCRIPT}</script>")).count(),
            1
        );
        assert_eq!(
            page.matches(&format!("<style>\n{STYLE}</style>")).count(),
            1
        );
        assert_harmless(&page, "a sample");
        assert_all_is_shown(&page, "a sample");
        assert!(!page.contains("NaN") && !page.contains("inf "));
    }
}

/// The scripts of pages that are saved already, ours included. A changed script gets a line of its own here and in
/// `contracts/pages.json`; no line goes, or the pages made with it stop working.
const SAVED: [&str; 1] = ["sha256-zKX5OxnC72zdnlDIxm3x5ogNDp2lPoXRyVYUOfHYhI8="];

#[test]
fn the_servers_let_our_scripts_run() {
    let pages: Value = serde_json::from_str(jarvis_contracts::PAGES).unwrap();
    // A tag added to this list belongs in `assert_harmless` too.
    let closed = pages["document"]["closed"].as_array().unwrap();
    let named = closed.iter().filter_map(Value::as_str);
    let (metas, others): (Vec<_>, Vec<_>) = named.partition(|tag| tag.starts_with("meta"));
    assert_eq!(others, ["link", "iframe", "frame", "object", "embed"]);
    assert_eq!(metas.len(), 1);
    let known = pages["document"]["scripts"].as_array().unwrap();
    let ours = format!("sha256-{}", STANDARD.encode(Sha256::digest(SCRIPT)));
    assert!(SAVED.contains(&&*ours), "{ours} is new");
    for script in SAVED {
        assert!(known.contains(&json!(script)), "{script} is not known");
    }
}

#[test]
fn a_page_loads_nothing_and_its_links_open_apart() {
    for sample in SAMPLES {
        let page = page(serde_json::from_str(sample).unwrap()).unwrap();
        let shown = page.replace(SCRIPT, "").replace(STYLE, "");
        let shown = &shown[..shown.find("<!-- jarvis-report").unwrap()];
        for tag in [
            "<link",
            "<iframe",
            "<object",
            "<embed",
            "<base",
            "<form",
            "<img",
            "<video",
            "<audio",
            "<source",
            " src=",
            " integrity=",
            "@import",
        ] {
            assert!(!shown.contains(tag), "{tag}");
        }
        for link in shown.split("<a ").skip(1) {
            let link = &link[..link.find('>').unwrap()];
            assert!(
                link.contains("href=\"#")
                    || link.contains("target=\"_blank\"")
                        && link.contains("rel=\"noopener noreferrer\""),
                "{link}"
            );
        }
    }
    let linked = "[a](https://example.com/a) <link rel=x href=y> ![b](https://example.com/b.png) [c](mailto:a@example.com)";
    let page = page(json!({"kind": "report", "title": "x", "sections": [
        {"name": "A", "icon": "summary", "content": linked}
    ]}))
    .unwrap();
    assert_eq!(page.matches("target=\"_blank\"").count(), 3);
    assert!(!page.contains("<link"));
}

#[test]
fn the_script_finds_what_it_asks_for() {
    let page = page(serde_json::from_str(SAMPLES[1]).unwrap()).unwrap();
    for id in [
        "theme", "menu", "index", "sheet", "close", "content", "sections",
    ] {
        assert_eq!(page.matches(&format!(" id=\"{id}\"")).count(), 1, "{id}");
    }
    let links: Vec<_> = page
        .split("<li><a href=\"#")
        .skip(1)
        .map(|rest| rest.split_once('"').unwrap().0)
        .collect();
    assert_eq!(links.len(), 7);
    for link in links {
        assert!(
            page.contains(&format!("<section tabindex=\"-1\" id=\"{link}\"")),
            "{link}"
        );
    }
}

#[test]
fn a_section_may_be_named_like_a_part_of_the_frame() {
    let names = [
        "Menu",
        "Content",
        "menu",
        "Source 1",
        "מבוא",
        "Title",
        "All sources",
    ];
    let sections: Vec<_> = names
        .iter()
        .map(|name| json!({"name": name, "icon": "steps", "content": "x"}))
        .collect();
    let page = page(
        json!({"kind": "report", "title": "דוח", "sections": sections, "sources": [{"text": "s"}]}),
    )
    .unwrap();
    assert_harmless(&page, "names");
    assert!(
        page.contains("id=\"menu-2\"")
            && page.contains("id=\"menu-3\"")
            && page.contains("id=\"section-5\"")
    );
    assert!(page.contains(
        "<main id=\"content\" tabindex=\"-1\" data-kind=\"Research report\" dir=\"rtl\">"
    ));
}

#[test]
fn what_a_page_was_made_from_comes_back() {
    for sample in SAMPLES {
        let given: Report = serde_json::from_str(sample).unwrap();
        assert_eq!(read(&create(given.clone()).unwrap()).unwrap(), given);
    }
}

#[test]
fn an_update_changes_what_it_names_and_nothing_else() {
    let page = page(serde_json::from_str(SAMPLES[0]).unwrap()).unwrap();
    let before = read(&page).unwrap();
    let changes = json!({
        "status": "High",
        "sections": [
            {"name": "Key findings", "content": "New words."},
            {"name": "Open questions & limitations", "content": ""},
            {"name": "Costs", "icon": "comparison", "content": "None."},
        ],
    });
    let after = read(&update(&page, serde_json::from_value(changes).unwrap()).unwrap()).unwrap();
    assert_eq!(
        (&*after.status, &after.title, &after.facts, &after.sources),
        ("High", &before.title, &before.facts, &before.sources)
    );
    let names: Vec<_> = after.sections.iter().map(|one| &*one.name).collect();
    assert_eq!(
        names,
        [
            "Executive summary",
            "Key findings",
            "Evidence & comparison",
            "Methodology & sources",
            "Next steps & trade-offs",
            "Costs"
        ]
    );
    assert_eq!(
        (&*after.sections[1].content, &*after.sections[1].icon),
        ("New words.", "findings")
    );
    assert_eq!(after.sections[2], before.sections[2]);
    for (changes, says) in [
        (
            json!({"sections": [{"name": "Nowhere", "content": ""}]}),
            "There is no section named \"Nowhere\".",
        ),
        (
            json!({"sections": [{"name": "Nowhere", "content": "x"}]}),
            "The new section \"Nowhere\" needs an icon.",
        ),
        (json!({"title": " "}), "The title is empty."),
    ] {
        let wrong = update(&page, serde_json::from_value(changes).unwrap()).unwrap_err();
        assert_eq!(wrong.0, says);
    }
}

#[test]
fn only_an_untouched_page_of_ours_is_read() {
    let page = page(serde_json::from_str(SAMPLES[0]).unwrap()).unwrap();
    let edited = Wrong("This page is not a report or plan as Jarvis built it.".into());
    assert_eq!(
        read(&page.replacen("Moderate", "Certain", 1)).unwrap_err(),
        edited
    );
    let (before, comment) = page.rsplit_once("\n<!-- jarvis-report ").unwrap();
    let comment = comment.replacen("Moderate", "Certain", 1);
    assert_eq!(
        read(&format!("{before}\n<!-- jarvis-report {comment}")).unwrap_err(),
        edited
    );
    for other in [
        "",
        "<!doctype html><p>x",
        "<!doctype html><script>1</script>",
        before,
        &format!("{page}<script>1</script>"),
    ] {
        assert_eq!(read(other).unwrap_err().0, edited.0);
    }
}

#[test]
fn a_small_text_makes_no_huge_page_and_takes_no_time() {
    let wide = format!("| {} |\n|{}\n", "x ".repeat(6_000), "---|");
    let rows = "| a |\n".repeat(4_000);
    let columns = format!(
        "|{}\n|{}\n{}",
        " abcdefgh |".repeat(900),
        "---|".repeat(900),
        "| a |\n".repeat(4_000)
    );
    let citations = "[1]".repeat(13_000);
    let texts = [
        wide + &rows,
        columns,
        citations,
        "[".repeat(40_000),
        "*".repeat(40_000),
        "`".repeat(39_999),
        "<".repeat(40_000),
        "&".repeat(40_000),
        "[a](".repeat(10_000),
        "*a_ ".repeat(10_000),
        "x\n".repeat(20_000),
        "<!--".repeat(10_000),
        format!("```rust\n{}\n```", "\"a ".repeat(13_000)),
        format!("```rust\n{}\n```", "/* ".repeat(13_000)),
        format!("```rust\n{}\n```", "'".repeat(39_000)),
        "[a]: b\n".repeat(5_700),
        "zq9 &q".repeat(6_000),
    ];
    for text in texts {
        let started = Instant::now();
        let mut given = report("plan", &text);
        given["sources"][0]["text"] = json!("y".repeat(600));
        if let Ok(page) = page(given) {
            assert!(page.len() <= 262_144);
        }
        let took = started.elapsed();
        assert!(
            took.as_secs() < 3,
            "{took:?} for {:?}",
            &text[..text.floor_char_boundary(20)]
        );
    }
    for deep in ["> ".repeat(500) + "x", "- ".repeat(500) + "x"] {
        let wrong = page(report("report", &deep)).unwrap_err();
        assert_eq!(
            wrong.0,
            "The lists or quotes of a section lie too deep in each other."
        );
    }
}

#[test]
fn a_chart_is_drawn_whole_or_shown_as_its_text() {
    let chart = |body: &str| page(report("report", &format!("```chart\n{body}\n```"))).unwrap();
    let drawn = |page: &str| page.contains("<figure class=\"chart\">");
    let good = [
        r#"{"type":"bar","labels":["a"],"series":[{"values":[0]}]}"#,
        r#"{"type":"bar","labels":["a","b"],"series":[{"values":[1e15,-1e15]}]}"#,
        r#"{"type":"hbar","labels":["a","b"],"series":[{"values":[-3,null]}]}"#,
        r#"{"type":"line","labels":["a"],"series":[{"values":[5]}]}"#,
        r#"{"type":"line","labels":["a","b"],"series":[{"values":[1e-9,2e-9]}]}"#,
        r#"{"type":"area","labels":["a","b"],"series":[{"values":[-5,-6]}]}"#,
        r#"{"type":"donut","labels":["a","b"],"series":[{"values":[0,1]}]}"#,
        r#"{"type":"scatter","points":[{"x":0,"y":0}]}"#,
    ];
    for body in good {
        let page = chart(body);
        assert!(drawn(&page), "{body}");
        assert!(!page.contains("NaN") && !page.contains("inf"), "{body}");
        assert_harmless(&page, body);
    }
    let many = |count: usize| vec!["1"; count].join(",");
    let bad = [
        "not json".to_owned(),
        r#"{"type":"radar","labels":["a"],"series":[{"values":[1]}]}"#.into(),
        r#"{"type":"bar","labels":["a"],"series":[]}"#.into(),
        r#"{"type":"bar","labels":["a"],"series":[{"values":[1,2]}]}"#.into(),
        r#"{"type":"bar","labels":["a"],"series":[{"values":[null]}]}"#.into(),
        r#"{"type":"bar","labels":["a"],"series":[{"values":["1"]}]}"#.into(),
        r#"{"type":"bar","labels":["a"],"series":[{"values":[1e300]}]}"#.into(),
        r#"{"type":"bar","labels":["a"],"series":[{"values":[1e999]}]}"#.into(),
        r#"{"type":"bar","title":"a","title":"b","labels":["a"],"series":[{"values":[1]}]}"#.into(),
        r#"{"type":"donut","labels":["a","b"],"series":[{"values":[-1,2]}]}"#.into(),
        r#"{"type":"donut","labels":["a"],"series":[{"values":[0]}]}"#.into(),
        r#"{"type":"scatter","labels":["hidden"],"points":[{"x":0,"y":0}]}"#.into(),
        format!(
            r#"{{"type":"line","labels":["{}"],"series":[{{"values":[1]}}]}}"#,
            "a".repeat(121)
        ),
        format!(
            r#"{{"type":"line","labels":[{}],"series":[{{"values":[{}]}}]}}"#,
            vec!["\"a\""; 49].join(","),
            many(49)
        ),
        format!(
            r#"{{"type":"line","labels":["a"],"series":[{}]}}"#,
            [r#"{"values":[1]}"#; 7].join(",")
        ),
    ];
    for body in bad {
        let page = chart(&body);
        assert!(!drawn(&page), "{body}");
        assert_all_is_shown(&page, &body);
    }
}

#[test]
fn a_chart_shows_every_name_and_number_it_carries() {
    for shape in ["bar", "hbar", "line", "area", "donut", "scatter"] {
        let mut chart = json!({
            "type": shape, "title": "Title", "subtitle": "Subtitle", "unit": "Unit",
            "xLabel": "Across", "yLabel": "Up", "labels": ["LabelA", "LabelB"],
            "series": [{"name": "Name", "values": [1234.5, 7]}],
        });
        if shape == "scatter" {
            chart["labels"] = json!([]);
            chart["series"] = json!([{"name": "Name", "points": [{"x": 1234.5, "y": 7, "label": "LabelA LabelB"}]}]);
        }
        let page = page(report("report", &format!("```chart\n{chart}\n```"))).unwrap();
        let (_, figure) = page.split_once("<figure class=\"chart\">").unwrap();
        let (figure, _) = figure.split_once("</figure>").unwrap();
        let said: String = figure
            .split('<')
            .filter_map(|part| part.split_once('>'))
            .map(|(_, text)| format!("{text}\n"))
            .collect();
        for text in [
            "Title", "Subtitle", "Unit", "Across", "Up", "LabelA", "LabelB", "Name", "1,234.5", "7",
        ] {
            assert!(said.contains(text), "{shape}: {text}");
        }
    }
}

#[test]
fn a_plan_says_how_far_each_phase_has_come() {
    let page = page(serde_json::from_str(SAMPLES[1]).unwrap()).unwrap();
    let states: Vec<_> = page
        .split("data-state=\"")
        .skip(1)
        .filter_map(|rest| rest.split_once('"'))
        .map(|(state, _)| state)
        .collect();
    assert_eq!(
        states[states.len() - 3..],
        ["Complete", "In progress", "Planned"]
    );
}

#[test]
fn a_report_that_cannot_be_built_says_why() {
    let with = |change: fn(&mut Value)| {
        let mut given = report("report", "x");
        change(&mut given);
        page(given).unwrap_err().0
    };
    let icons = "The icon of \"First\" must be one of: summary, goal, findings, comparison, design, steps, phases, files, risks, checks, questions, sources.";
    assert_eq!(with(|r| r["sections"][0]["icon"] = json!("rocket")), icons);
    assert_eq!(
        with(|r| r["sections"] = json!([])),
        "Give at least one section."
    );
    assert_eq!(
        with(|r| r["title"] = json!("x".repeat(121))),
        "The title is longer than 120 characters."
    );
    assert_eq!(
        with(|r| r["sections"][0]["content"] = json!(" \n")),
        "The section \"First\" is empty."
    );
    assert_eq!(
        with(|r| {
            let one = r["sections"][0].clone();
            r["sections"] = json!([one, one])
        }),
        "Two sections are named \"First\"."
    );
    assert_eq!(
        with(|r| r["facts"] = json!(vec![json!({"label": "a", "value": "b"}); 7])),
        "Use at most 6 facts."
    );
}

#[test]
fn the_tool_program_calls_it_by_name() {
    let made = call("report_create", report("report", "x")).unwrap();
    let page = &made["done"]["page"];
    let kept = call("report_read", json!({"page": page})).unwrap();
    assert_eq!(kept["done"]["report"]["title"], "A title");
    let changed = call(
        "report_update",
        json!({"page": page, "changes": {"title": "Another"}}),
    )
    .unwrap();
    assert!(
        changed["done"]["page"]
            .as_str()
            .unwrap()
            .contains("<title>Another · Research report</title>")
    );
    let wrong = call("report_create", json!({"kind": "html", "title": "secret"})).unwrap();
    assert_eq!(
        wrong["failed"]["text"],
        "The fields of the report do not have the form of the tool."
    );
    assert_eq!(call("report_delete", json!({})), None);
}

/// What a visitor is sent holds only what the page shows: the comment stays with the owner.
#[test]
fn a_shown_page_carries_nothing_of_what_it_was_made_from() {
    for content in [
        "Hello.\n\n[&x;]: &salary;&is;&4111; \"&hunter2;\"",
        "| a | b |\n|---|---|\n| 1 | 2 | &secret; &word; |",
        "1. one\n555123456. two",
        "Hello.\n\n[☃]: ☃☃🔑",
        "Bob is here.\n\n[Bob]: Alice.is.secret \"Alice does like Bob\"",
        "```chart\n{\"type\":\"bar\",\"labels\":[\"a\"],\"series\":[{\"values\":[1.000000000000000000005551234567]}]}\n```",
    ] {
        let made = page(report("report", content)).unwrap();
        let shown = jarvis_reports::shown(&made).unwrap();
        assert!(!shown.contains("jarvis-report") && !shown.contains("<!--"));
        assert_eq!(made.split_once("\n<!-- jarvis-report").unwrap().0, shown);
        assert!(!shown.contains("5551234567"), "{content}");
    }
}

/// Whoever knows the digest can write a page that is read. What is sent is built anew all the same.
#[test]
fn a_forged_page_is_sent_as_our_code_builds_it() {
    let made = page(report("report", "Text.")).unwrap();
    let (honest, comment) = made.split_once("\n<!-- jarvis-report ").unwrap();
    let source =
        &comment[comment.find("\"report\":").unwrap() + 9..comment.len() - "} -->\n".len()];
    let body = "<!doctype html><script>alert(1)</script>";
    let digest = Sha256::digest(format!("{body}{source}"));
    let digest: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
    let forged =
        format!("{body}\n<!-- jarvis-report {{\"digest\":\"{digest}\",\"report\":{source}}} -->\n");
    assert!(jarvis_reports::read(&forged).is_ok());
    assert_eq!(jarvis_reports::shown(&forged).unwrap(), honest);
    assert!(jarvis_reports::shown("<p>not ours").is_err());
}

#[test]
fn letters_that_nobody_sees_are_left_out() {
    let hidden = "a\u{e0041}\u{e0042}b\u{200b}c\u{202e}d\u{2063}e\u{e0101}f\u{3164}g\u{200d}\u{200d}\u{200c}h";
    let shown = jarvis_reports::shown(&page(report("report", hidden)).unwrap()).unwrap();
    assert!(shown.contains("abcdefgh"), "{shown}");
    // One for each letter would do for a message, too.
    let one_each = [
        "\u{fe00}", "\u{fe0d}", "\u{fe0f}", "\u{200c}", "\u{200d}", "\u{200e}",
    ];
    for unseen in one_each {
        for words in ["Plain", "שלום\u{fe00}", "1 2", "字体"] {
            if words.starts_with('ש') && unseen == "\u{200e}" {
                continue; // has an effect there
            }
            let carrying: String = words.chars().map(|c| format!("{c}{unseen}")).collect();
            for content in [carrying.clone(), format!("```py\n{carrying}\n```")] {
                let shown = shown_of(&content);
                assert!(!shown.contains(unseen), "{unseen:?} in {words}");
            }
        }
    }
    for kept in [
        "👩\u{200d}💻 ❤\u{fe0f}\u{200d}🔥 1\u{fe0f}\u{20e3} ☺\u{fe0e}",
        "שלום\u{200f} C++\u{200e} \u{200f}(1)",
        "می\u{200c}خواهم क\u{94d}\u{200d}ष",
    ] {
        assert!(shown_of(kept).contains(kept), "{kept}");
        assert!(
            shown_of(&format!("```py\n{kept}\n```")).contains('\u{200d}')
                == kept.contains('\u{200d}')
        );
    }
}

fn shown_of(content: &str) -> String {
    jarvis_reports::shown(&page(report("report", content)).unwrap()).unwrap()
}

/// The drawing in a section with this diagram, or None when it stays text.
fn drawn(code: &str) -> Option<String> {
    let page = page(report("report", &format!("```mermaid\n{code}\n```"))).unwrap();
    assert_harmless(&page, code);
    let (_, after) = page.split_once("<figure class=\"diagram")?;
    Some(after.split_once("</figure>").unwrap().0.to_owned())
}

fn about(code: &str) -> String {
    let drawing = drawn(code).unwrap_or_else(|| panic!("stays text: {code}"));
    let (_, after) = drawing.split_once("role=\"img\" aria-label=\"").unwrap();
    after.split_once('"').unwrap().0.to_owned()
}

#[test]
fn a_flowchart_is_drawn_with_all_it_says() {
    for (code, said) in [
        ("graph TD; A-->B", "A to B"),
        (
            "flowchart LR\nA[Tide table] -->|high| B{Go?}",
            "Tide table to Go? (high)",
        ),
        (
            "flowchart\nA -- at noon --> B -.-> C ==> D",
            "A to B (at noon); B to C; C to D",
        ),
        ("graph RL\nA & B --> C\nD", "A to C; B to C; D"),
        (
            "graph BT\na-b.c<-->d_e\nd_e---f",
            "a-b.c to and from d_e; d_e with f",
        ),
        (
            "graph TD\nA(\"one (1) [x]\") --> B[/two/]",
            "one (1) [x] to two",
        ),
        (
            "graph TD\nA[one<br/>two] --o B:::hot\nclassDef hot fill:#f00",
            "one two to B",
        ),
        (
            "graph TD\n%% a note\nA --> A\nstyle A fill:#fff\nstyle --> A",
            "A to A; style to A",
        ),
        ("---\ntitle: x\n---\ngraph TD\nA ~~~ B", "A; B"),
        (
            "graph TD\nA[שלום] --> B[café #amp; 5 #35;]",
            "שלום to café &amp; 5 #",
        ),
        (
            "graph TD\nsubgraph one[First]\nA-->B\nend\nsubgraph Second\ndirection LR\nC\nend\nB-->C",
            "A to B; B to C",
        ),
    ] {
        assert_eq!(about(code), format!("Flowchart: {said}"), "{code}");
    }
}

#[test]
fn a_sequence_is_drawn_with_all_it_says() {
    let said = about(
        "sequenceDiagram\nautonumber\nactor U as Reader\nU->>+app-x: Asks: when?\nloop twice\napp-x-->>-U: Soon\nend\nNote over U,app-x: Both wait\nU-xU: Leaves",
    );
    assert_eq!(
        said,
        "Sequence diagram: Reader to app-x: Asks: when?; loop: twice; app-x to Reader: Soon; Note: Both wait; Reader to Reader: Leaves"
    );
}

#[test]
fn a_diagram_that_cannot_be_drawn_whole_stays_text_and_is_named() {
    let many = |count: usize| {
        let links: Vec<_> = (0..count)
            .map(|at| format!("n{at} --> n{}", at + 1))
            .collect();
        format!("graph TD\n{}", links.join("\n"))
    };
    assert!(drawn(&many(59)).is_some());
    let talk = |count: usize| format!("sequenceDiagram\n{}", "a->>b: hi\n".repeat(count));
    assert!(drawn(&talk(80)).is_some());
    for (code, name) in [
        ("graph TD\nA --> B\nthis is not one".to_owned(), "Flowchart"),
        ("graph TD\nA[never closed --> B".to_owned(), "Flowchart"),
        ("graph TD\nsubgraph s\nA".to_owned(), "Flowchart"),
        (
            "graph TD\nsubgraph s\nA\nend\nB --> s".to_owned(),
            "Flowchart",
        ),
        ("graph TD".to_owned(), "Flowchart"),
        (many(60), "Flowchart"),
        (format!("graph TD\nA[{}]", "wide ".repeat(40)), "Flowchart"),
        (
            format!("graph TD\n%% {}\nA-->B", "x".repeat(12_000)),
            "Flowchart",
        ),
        (talk(81), "Sequence diagram"),
        (
            "sequenceDiagram\nA->>B: hi\nloop x".to_owned(),
            "Sequence diagram",
        ),
        ("sequenceDiagram\nwhat".to_owned(), "Sequence diagram"),
        ("classDiagram\nA <|-- B".to_owned(), "Class diagram"),
        ("stateDiagram-v2\n[*] --> A".to_owned(), "State diagram"),
        (
            "erDiagram\nA ||--o{ B : has".to_owned(),
            "Entity relationship diagram",
        ),
        ("somethingNew\nx".to_owned(), "Diagram"),
        (String::new(), "Diagram"),
    ] {
        let given = report("report", &format!("```mermaid\n{code}\n```"));
        let page = page(given).unwrap();
        assert!(!page.contains("<figure class=\"diagram"), "{code}");
        assert!(page.contains(&format!("{name}\n  <button")), "{code}");
    }
}

#[test]
fn no_diagram_makes_the_page_slow_or_leaves_its_frame() {
    // Every node linked with the next ones, back and forth, in groups.
    let mut code = "graph TD\n".to_owned();
    for at in 0..56 {
        code += &format!("n{at}[node {at}] -- a word --> n{}\n", at * 7 % 57);
        code += &format!("n{} --> n{at}\n", at + 1);
    }
    let started = Instant::now();
    let drawing = drawn(&code).unwrap();
    for hostile in [
        "[",
        "(",
        "-",
        "a&",
        "-.",
        "A--",
        "subgraph a\n",
        "#",
        "<",
        "\"",
        "A-->|",
    ] {
        let code = format!("graph TD\n{}", hostile.repeat(11_000 / hostile.len()));
        assert!(drawn(&code).is_none(), "{hostile}");
        drawn(&format!(
            "sequenceDiagram\n{}",
            hostile.repeat(11_000 / hostile.len())
        ));
    }
    assert!(started.elapsed().as_secs() < 5);
    let sizes = drawing.split_once("viewBox=\"0 0 ").unwrap().1;
    let mut sizes = sizes.split(['"', ' ']).map(|size| size.parse::<f64>());
    let (wide, high) = (
        sizes.next().unwrap().unwrap(),
        sizes.next().unwrap().unwrap(),
    );
    let moved = drawing
        .split_once("translate(")
        .unwrap()
        .1
        .split_once(')')
        .unwrap()
        .0;
    let (dx, dy) = moved.split_once(' ').unwrap();
    let (dx, dy): (f64, f64) = (dx.parse().unwrap(), dy.parse().unwrap());
    for path in drawing.split("<path class=\"link\" d=\"M").skip(1) {
        let (x, rest) = path.split_once(',').unwrap();
        let y = rest.split([' ', '"']).next().unwrap();
        let (x, y) = (
            x.parse::<f64>().unwrap() + dx,
            y.parse::<f64>().unwrap() + dy,
        );
        assert!((0.0..=wide).contains(&x) && (0.0..=high).contains(&y));
    }
}
