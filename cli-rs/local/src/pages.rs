//! `read_file`: gives a part of a text file by its lines, and says where the rest is.
use crate::{
    Error, Local, Result, SCAN, digest,
    encoding::{Encoding, decode},
    files::{Inspection, mismatch},
    storage,
};
use regex::Regex;
use serde_json::{Value, json};
use std::{path::Path, sync::LazyLock};

/// A file up to this long comes whole. Of a longer one the first part comes, unless lines are named.
const SHORT: usize = 12_000;
const FIRST: usize = 8_000;
/// How much of the budget the note and the tags around the text take.
const ROOM: usize = 260;
/// The most an outline takes, in lines and characters.
const OUTLINE: (usize, usize) = (60, 2_400);

/// The parts of a file that one request was given, as its text was at `revision`.
#[derive(Default)]
pub(crate) struct Given {
    revision: String,
    parts: Vec<(usize, usize)>,
}

/// Lines that say what comes below them: headings, functions, types and keys.
static MARKS: LazyLock<Option<Regex>> = LazyLock::new(|| {
    let words = r"(?:(?:pub(?:\([a-z]+\))?|public|private|protected|internal|static|async|export|default|abstract|final|sealed|override|virtual|unsafe|extern|const|declare|partial|inline)\s+)*";
    let kinds = r"(?:fn|def|class|struct|enum|trait|impl|interface|function\*?|func|type|module|namespace|record|macro_rules!|sub|proc|procedure)\b";
    let sql = r"create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+|unique\s+)*(?:table|view|index|function|procedure|trigger)\b";
    let method = r"(?:public|private|protected|internal|static)\s[\w<>\[\],.?\s]*\w+\s*\(";
    Regex::new(&format!(
        r#"(?i)^(?:\#{{1,4}}\s+\S|\[[^\]]+\]\s*$|[A-Za-z_][\w.-]*\s*:(?:\s|$)|  "[^"]+"\s*:|{sql}|(?-i)\s{{0,8}}(?:{words}{kinds}|{method})|(?:export\s+)?(?:const|let|var)\s+\w+\s*=\s*(?:async\s*)?(?:\(|function))"#
    ))
    .ok()
});

/// What lies in the lines from `from` on (one-based): a number and a name for each part.
/// The least indented come first when there is no room for all.
fn outline(content: &str, from: usize) -> String {
    let Some(marks) = &*MARKS else {
        return String::new();
    };
    let found: Vec<(usize, usize, String)> = (content.lines().enumerate().skip(from - 1))
        .filter(|(_, line)| line.len() < 400 && marks.is_match(line))
        .map(|(index, line)| {
            let indent = line.len() - line.trim_start().len();
            let name: String = line.trim().chars().take(80).collect();
            (index + 1, indent, name)
        })
        .collect();
    let mut deep = found.iter().map(|row| row.1).max().unwrap_or(0);
    loop {
        let rows: Vec<_> = (found.iter().filter(|row| row.1 <= deep))
            .map(|(line, _, name)| format!("{line} {name}"))
            .collect();
        let size: usize = rows.iter().map(|row| row.chars().count() + 1).sum();
        if rows.len() <= OUTLINE.0 && size <= OUTLINE.1 {
            return rows.join("\n");
        }
        let Some(less) = found.iter().map(|row| row.1).filter(|&n| n < deep).max() else {
            // One level that is too long: some of it, spread over the file.
            let step = (rows.len().div_ceil(OUTLINE.0)).max(size.div_ceil(OUTLINE.1));
            return rows
                .into_iter()
                .step_by(step)
                .collect::<Vec<_>>()
                .join("\n");
        };
        deep = less;
    }
}

impl Local {
    pub(crate) fn read_page(&mut self, path: &Path, args: &Value) -> Result<Value> {
        let (bytes, info) = storage::read(path, SCAN)?;
        if args.get("revision").is_some_and(|v| v != &info.revision) {
            return Err(mismatch("read_file"));
        }
        let (content, encoding) = decode(&bytes)?;
        let number = |name: &str| args[name].as_u64().map(|n| n as usize);
        // Saved chats and other programs still say from_line.
        let from = number("offset").or(number("from_line")).unwrap_or(1).max(1);
        let asked = number("lines");
        let char = number("from_char").unwrap_or(1).max(1);
        let total = content.lines().count();
        let start = if from == 1 {
            0
        } else {
            let line = content.match_indices('\n').nth(from - 2);
            line.map(|(at, _)| at + 1)
                .filter(|_| from <= total)
                .ok_or_else(|| {
                    Error::invalid(&format!(
                        "The file has {total} lines. offset is the number of the line to begin at."
                    ))
                })?
        };
        let line = content[start..].split('\n').next().unwrap_or_default();
        let byte = start
            + (line.char_indices().nth(char - 1).map(|(at, _)| at))
                .or((char == 1).then_some(0))
                .ok_or_else(|| {
                    Error::invalid(&format!(
                        "Line {from} has {} characters. from_char is where to begin in it.",
                        line.chars().count()
                    ))
                })?;
        let ranged = asked.is_some() || from > 1 || char > 1;
        let mut room = self.budget.saturating_sub(ROOM);
        if !ranged && content.len() > SHORT && content.chars().nth(SHORT).is_some() {
            room = room.min(FIRST);
        }
        let mut end = byte;
        // The end of the last whole line that fits. A line that does not fit alone is cut.
        let mut whole_lines = byte;
        let mut lines = asked.unwrap_or(usize::MAX);
        for ch in content[byte..].chars() {
            let width = if matches!(ch, '<' | '>') { 4 } else { 1 };
            if room < width || lines == 0 {
                break;
            }
            room -= width;
            end += ch.len_utf8();
            if ch == '\n' {
                lines -= 1;
                whole_lines = end;
            }
        }
        if byte == end && end < content.len() {
            return Err(Error::invalid("Insufficient room to deliver this page."));
        }
        if end < content.len() && whole_lines > byte {
            end = whole_lines;
        }
        let label = self.label(path);
        let more = end < content.len();
        // Where the next part begins.
        let next = content[..end].bytes().filter(|&b| b == b'\n').count() + 1;
        let line_start = content[..end].rfind('\n').map_or(0, |at| at + 1);
        let next_char = content[line_start..end].chars().count() + 1;
        let last = if next_char > 1 || next == 1 {
            next
        } else {
            next - 1
        };
        let told = self.told_already(&label, &info.revision, byte, end);
        let page = if told { "" } else { &content[byte..end] };
        let whole = self.inspected(&label, &info.revision, byte, end, content.len());
        let own = self
            .turn
            .created
            .get(&label)
            .is_some_and(|d| *d == digest(&content));
        let mut note = format!(
            "Local revision {} for read_file only, same path. ",
            info.revision
        );
        note.push_str(&if total == 0 {
            "The file is empty.".into()
        } else if byte == 0 && !more {
            format!(
                "Complete: {total} {}.",
                if total == 1 { "line" } else { "lines" }
            )
        } else {
            format!("Lines {from}-{last} of {total}.")
        });
        if told {
            note.push_str(" Not sent again: you were given these lines in this request, and they are unchanged. Look above. Ask once more if they are gone.");
        }
        if more {
            let within = if next_char > 1 {
                format!(" and from_char={next_char}")
            } else {
                String::new()
            };
            note.push_str(&format!(
                " Continue with offset={next}{within} and this revision, only if you need more."
            ));
        }
        let mut result = json!({"ok":true,"text":page,"path":label,"origin":"file",
            "note":note,"revision":info.revision,"lines":total,
            "next_offset":next,"truncated":more,"whole":whole,"reference":format!("{label} · line {from} · revision {}",&info.revision[..12])});
        if next_char > 1 && more {
            result["next_char"] = json!(next_char);
        }
        if more && !ranged {
            let rest = outline(&content, next);
            if !rest.is_empty() {
                result["outline"] = json!(rest);
            }
        }
        if encoding == Encoding::Unknown {
            let note = result["note"].as_str().unwrap_or_default();
            result["note"] = json!(format!(
                "{note} This is no UTF-8 text. What could not be read shows as \u{fffd}, and the file cannot be changed here."
            ));
        }
        if self.in_tool_results(path) {
            result["persisted_output"] = json!(true);
        }
        if own {
            result["entries"] = json!([{"namespace":"local","source":"read_file","path":label,"revision":info.revision}]);
            result["prose"] = json!("");
        }
        Ok(result)
    }

    /// Whether this request was given all of this part before, as it is now. Asked for it once more,
    /// the model gets it: what it was given may be gone from its view.
    fn told_already(&mut self, label: &str, revision: &str, from: usize, to: usize) -> bool {
        let given = self.turn.given.entry(label.to_owned()).or_default();
        if given.revision != revision {
            *given = Given {
                revision: revision.to_owned(),
                parts: vec![],
            };
        }
        let mut at = from;
        while let Some(end) = (given.parts.iter())
            .filter(|part| part.0 <= at && at < part.1)
            .map(|part| part.1)
            .max()
        {
            at = end;
            if at >= to {
                break;
            }
        }
        if from < to && at >= to {
            given.parts.clear();
            return true;
        }
        given.parts.push((from, to));
        false
    }

    /// Notes what was read, for the edits that need it. Returns whether that is all of the file.
    fn inspected(
        &mut self,
        label: &str,
        revision: &str,
        byte: usize,
        end: usize,
        length: usize,
    ) -> bool {
        let message = self.turn.message;
        let mut seen = self
            .turn
            .inspections
            .remove(label)
            .filter(|seen| seen.revision == revision)
            .unwrap_or_else(|| Inspection::new(revision));
        seen.pages.push((byte, end, message));
        seen.message = message;
        while let Some(next) = (seen.pages.iter())
            .filter(|page| page.0 <= seen.end && seen.end < page.1)
            .map(|page| page.1)
            .max()
        {
            seen.end = next;
        }
        let whole = seen.end == length;
        self.turn.inspections.insert(label.to_owned(), seen);
        whole
    }
}
