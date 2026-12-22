use super::{Ink, Row, cells, markdown};
use crate::history::History;
use serde_json::json;

const WIDTHS: [usize; 4] = [28, 40, 65, 120];

fn render(s: &str, width: usize) -> Vec<Row> {
    let rows = markdown(s).wrap(width, "● ", Ink::Plain);
    for row in &rows {
        assert_eq!(row.width, cells(&row.text()));
        assert!(row.width <= width, "{width}: {row:?}");
    }
    rows
}

#[test]
fn soft_lines_reflow_but_explicit_breaks_survive_every_history_path() {
    let words: Vec<_> = (0..80).map(|i| format!("word{i}")).collect();
    let prose = words.join("\n");
    let tail = "\n\nA  \nB\\\nC\n\n- parent\n  - child\n\n> quote\n> wraps\n\n|x|y|\n|-|-|\n|1|2|\n\n```rs\n  2*3\n  4*5\n```";
    let source = format!("{prose}{tail}");
    for width in WIDTHS {
        let mut history = History::default();
        history.delta(&prose);
        assert_eq!(
            history.page(width, 500, "24h").rows,
            render(&words.join(" "), width)
        );
        history.delta(tail);
        let live = history.page(width, 500, "24h").rows;
        let lines: Vec<_> = live
            .iter()
            .map(|r| r.text().trim_end().to_owned())
            .collect();
        assert!(lines.windows(3).any(|w| w == ["  A", "  B", "  C"]));
        assert!(lines.windows(2).any(|w| w == ["  - parent", "    - child"]));
        assert!(lines.iter().any(|s| s == "  │ quote wraps"));
        assert!(lines.iter().any(|s| s == "  1 │ 2"));
        assert!(lines.windows(2).any(|w| w == ["    2*3", "    4*5"]));
        history.commit(&source, String::new());
        assert_eq!(history.page(width, 500, "24h").rows, live);
        history.load(&json!([{"role":"assistant","content":source}]));
        assert_eq!(history.page(width, 500, "24h").rows, live);
        assert_eq!(history.permanent(width, "24h"), live);
    }
}

#[test]
fn nested_items_hang_under_their_text_and_quotes_repeat() {
    let rows = render(
        "9. outer\n   - inner words that wrap over several lines\n10. last\n\n> quoted words that wrap onto a second row",
        28,
    );
    let lines = rows.iter().map(Row::text).collect::<Vec<_>>();
    assert_eq!(lines[0], "● 9. outer");
    assert!(lines[1].starts_with("     - inner"));
    assert!(lines[2].starts_with("       over"));
    assert_eq!(lines[3], "  10. last");
    assert_eq!(lines.iter().filter(|s| s.starts_with("  │ ")).count(), 2);
}

#[test]
fn heading_emphasis_strong_code_and_links_have_distinct_styles() {
    let rows = render(
        "# head\n\n*light* **heavy** `literal` [label](https://example.org)",
        65,
    );
    let inks = ["head", "light", "heavy", "literal", "label"].map(|word| {
        rows.iter()
            .flat_map(|r| &r.spans)
            .find(|s| s.text.contains(word))
            .unwrap()
            .ink
    });
    for (i, ink) in inks.iter().enumerate() {
        assert_ne!(*ink, Ink::Plain);
        assert!(!inks[..i].contains(ink));
    }
}

#[test]
fn tables_align_wide_cells_and_keep_all_values_when_stacked() {
    let source = "|Name|Flag|Cost|\n|:---|:---:|---:|\n|界|ab|7|\n|four|1234|1234|";
    for width in WIDTHS {
        let rows = render(source, width);
        assert_eq!(rows[1].text(), "  界   │  ab  │    7");
        assert_eq!(rows[2].text(), "  four │ 1234 │ 1234");
    }
    let long = "abcdefghij界".repeat(5);
    let rows = render(
        &format!("Name|Site\n---|---\n{long}|[Docs](https://example.org)"),
        28,
    );
    let text: String = rows.iter().map(Row::text).collect();
    assert!(text.contains("Name: ") && text.contains("Site: "));
    assert!(text.replace(' ', "").contains(&long));
    assert!(
        rows.iter()
            .flat_map(|r| &r.spans)
            .any(|s| s.text == "Docs" && s.link.as_deref() == Some("https://example.org"))
    );
}

#[test]
fn code_wrap_marks_only_visual_breaks_and_selection_recovers_source() {
    let signature =
        "    fn parse(first: 界面, other: usize, third: &str) -> Result<usize, Error> {  ";
    for width in WIDTHS {
        let mut rows = render(&format!("```rust\n{signature}\n```"), width);
        assert_eq!(rows.len() > 1, width < 80);
        for row in &rows[1..] {
            assert!(row.text().starts_with("  ↪ "));
            assert!(
                !row.text()
                    .trim_start_matches("  ↪ ")
                    .trim_start()
                    .starts_with([',', ')', ';'])
            );
        }
        assert_eq!(
            rows.iter_mut()
                .map(|r| r.select(0..usize::MAX))
                .collect::<String>(),
            signature
        );
    }
}

#[test]
fn syntax_diff_and_unknown_fences_preserve_literal_code() {
    let source = "```python\ndef f():\n    return 'x' + 2**3 # note\n```\n```diff\n-old\n+new\n context\n```\n```unknown\n  **2*3**\n```";
    let rows = render(source, 40);
    let ink = |word: &str| {
        rows.iter()
            .flat_map(|r| &r.spans)
            .find(|s| s.text.contains(word))
            .unwrap()
            .ink
    };
    assert_ne!(ink("return"), ink("'x'"));
    assert_ne!(ink("# note"), ink("'x'"));
    assert_eq!(ink("-old"), Ink::Error);
    assert_eq!(ink("+new"), Ink::Good);
    assert_eq!(ink("**2*3**"), Ink::Plain);
    assert!(rows.iter().any(|r| r.text() == "   context"));
    assert_eq!(markdown("    first\n    second").text(), "first\nsecond");
}

#[test]
fn literal_spacing_and_link_targets_survive_breaks() {
    let rows = render(
        "`let  x` [first  \nsecond](https://example.org)\n\n> a\n>\n> b",
        40,
    );
    assert_eq!(rows[0].text(), "● let  x first");
    assert_eq!(rows[1].text(), "  second");
    assert_eq!(rows[1].link(2).as_deref(), Some("https://example.org"));
    assert!(rows.iter().any(|r| r.text().trim() == "│"));
}

#[test]
fn narrow_table_offsets_increase_and_later_prose_is_stable() {
    let source = "a long heading for a table|b\n---|---\nxxxxxxxxxxxx|y\nxxxxxxxxxxxx|zz\n\nafter";
    let wide = render(source, 120);
    for width in [8, 12, 18, 28] {
        let narrow = render(source, width);
        assert!(
            narrow.windows(2).all(|p| p[0].start < p[1].start),
            "{narrow:?}"
        );
        assert_eq!(narrow.last().unwrap().start, wide.last().unwrap().start);
    }
}

#[test]
fn styled_text_does_not_leave_punctuation_alone() {
    let rows = render("abcdefghijklmnopq **abcdefgh**.", 28);
    assert_eq!(rows[1].text(), "  abcdefgh.");
}

#[test]
fn copy_preserves_tabs_blank_lines_and_only_source_newlines() {
    let source = "\tlet result = 2**3 + 4*5;  \n\n\treturn result;";
    for width in WIDTHS {
        let mut rows = render(&format!("```rust\n{source}\n```"), width);
        let mut copy = String::new();
        for (i, row) in rows.iter_mut().enumerate() {
            assert!(row.markdown);
            if i > 0 && !row.code_continuation {
                copy.push('\n');
            }
            assert!(!row.text().contains('\t'));
            copy.push_str(&row.select(0..usize::MAX));
        }
        assert_eq!(copy, source);
    }
}

#[test]
fn unified_diff_keeps_lines_indentation_and_operators() {
    let source = "--- a/file\n+++ b/file\n@@ -1,2 +1,2 @@\n-old 2*3\n+new 4*5\n  context";
    let rows = render(source, 40);
    assert_eq!(rows.len(), 6);
    assert_eq!(rows[3].text(), "  -old 2*3");
    assert_eq!(rows[4].text(), "  +new 4*5");
    assert_eq!(rows[5].text(), "    context");
    assert_eq!(rows[4].spans.last().unwrap().ink, Ink::Good);
}

#[test]
fn table_links_survive_wrapping_and_cannot_hide_destinations_or_controls() {
    let source = "a|b\n---|---\n[example.org](https://example.net/path)|[no](file:///bad) &#27;[2J\nplain|`a\tb`";
    for width in WIDTHS {
        let rows = render(source, width);
        let text: String = rows.iter().map(Row::text).collect();
        assert!(!text.chars().any(char::is_control));
        let links: String = rows
            .iter()
            .flat_map(|r| &r.spans)
            .filter_map(|s| {
                s.link.as_deref().map(|url| {
                    assert_eq!(url, "https://example.net/path");
                    s.text.as_str()
                })
            })
            .collect();
        assert_eq!(links, "https://example.net/path");
    }
}

#[test]
fn stars_between_digits_are_never_emphasis() {
    let shared: serde_json::Value =
        serde_json::from_str(include_str!("../../../contracts/cases/words.json")).unwrap();
    for case in shared["stars"].as_array().unwrap() {
        let row = markdown(case[0].as_str().unwrap());
        assert_eq!(row.text().trim(), case[1]);
        assert!(row.spans.iter().all(|span| span.ink == Ink::Plain));
    }
}
