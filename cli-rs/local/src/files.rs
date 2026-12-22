use crate::{
    Error, LIMIT, Local, MISSING, NO_ACCESS, Result, SCAN, action_hash, digest, inert,
    storage::{self, Dir, Info, absent, split},
    trust,
};
use jarvis_contracts::TEXTS;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
};

pub const SKIP: [&str; 4] = [".git", ".venv", "node_modules", "__pycache__"];

fn text(bytes: Vec<u8>) -> Result<String> {
    if bytes.contains(&0) {
        return Err(Error::invalid("Binary files are unsupported."));
    }
    String::from_utf8(bytes).map_err(|_| Error::invalid("Choose a UTF-8 text file."))
}

fn size(n: u64) -> String {
    if n >= 1_000_000 {
        format!("{:.2} MB", n as f64 / 1_000_000.0)
    } else if n >= 1000 {
        format!("{:.1} KB", n as f64 / 1000.0)
    } else {
        format!("{n} bytes")
    }
}

fn cursor(op: &str) -> &'static str {
    match op {
        "read_file" => "read_file only, same path",
        "search_files" => "search_files only, same path and query",
        _ => "list_files only, same path",
    }
}
fn mismatch(op: &str) -> Error {
    Error::new(
        "stale",
        "cursor_mismatch",
        format!(
            "Revision mismatch. Use the revision for {}. Restart this operation without offset or revision.",
            cursor(op)
        ),
    )
}
fn page_note(revision: &str, offset: usize, more: bool, op: &str) -> String {
    let end = if more {
        format!("Truncated. Continue with offset={offset} and this revision.")
    } else {
        "Complete.".into()
    };
    format!("Local revision {revision} for {}. {end}", cursor(op))
}

pub struct Inspection {
    pub revision: String,
    pub end: usize,
    pub message: u64,
}

#[derive(Default)]
struct Rows {
    hash: Sha256,
    offset: usize,
    index: usize,
    more: bool,
    used: usize,
    text: Vec<String>,
    entries: Vec<Value>,
    prose: Vec<String>,
}

impl Rows {
    fn add(
        &mut self,
        path: &str,
        info: &Info,
        line: String,
        excerpt: Option<String>,
        budget: usize,
    ) {
        let source = if excerpt.is_some() {
            "search_files"
        } else {
            "list_files"
        };
        for field in [source, path, &info.revision, &line] {
            self.hash.update(field.as_bytes());
            self.hash.update([0]);
        }
        self.index += 1;
        if self.index <= self.offset || self.more {
            return;
        }
        let cost = inert(&line).chars().count() + 1;
        if self.entries.len() >= if excerpt.is_some() { 100 } else { 200 }
            || self.used + cost > budget.saturating_sub(190)
        {
            self.more = true;
            return;
        }
        self.used += cost;
        self.text.push(line);
        self.entries.push(
            json!({"namespace":"local","source":source,"path":path,"revision":info.revision}),
        );
        if let Some(s) = excerpt {
            self.prose.push(s);
        }
    }
    fn finish(self, args: &Value) -> Result<Value> {
        let op = if args["query"].is_string() {
            "search_files"
        } else {
            "list_files"
        };
        let rev = format!("{:x}", self.hash.finalize());
        if args.get("revision").is_some_and(|v| v != &rev) {
            return Err(mismatch(op));
        }
        if self.more && self.entries.is_empty() {
            return Err(Error::invalid("Entry exceeds the available result budget."));
        }
        let end = self.offset + self.entries.len();
        let body = if self.text.is_empty() {
            "No entries.".into()
        } else {
            self.text.join("\n")
        };
        Ok(
            json!({"ok":true,"text":body,"entries":self.entries,"prose":self.prose.join("\n"),
            "note":page_note(&rev,end,self.more,op),"revision":rev,"next_offset":end,
            "origin":"file","truncated":self.more}),
        )
    }
}

impl Local {
    pub(crate) fn files(
        &mut self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        let result = self.files_at(name, args, cancel, approve);
        let raw = args["path"].as_str().unwrap_or_default();
        result.map_err(|mut e| {
            // A guessed root such as /workspace otherwise looks like a refusal.
            if [MISSING, NO_ACCESS].contains(&e.text.as_str())
                && Path::new(raw.trim()).is_absolute()
                && self
                    .resolve(raw)
                    .is_ok_and(|path| !path.starts_with(&self.root))
            {
                e.text.push_str(
                    " This path is outside the project folder. Use a path relative to it, such as src/main.ts.",
                );
            }
            e
        })
    }

    fn files_at(
        &mut self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        let raw = args["path"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or(".");
        let path = self.resolve(raw)?;
        if name == "write_file" && self.in_tool_results(&path) {
            return Err(Error::denied("Persisted tool outputs are read-only."));
        }
        if !(name == "read_file" && self.in_scratch(&path)) {
            self.target(&path, cancel, approve)?;
        }
        self.check(cancel)?;
        let result = match name {
            "read_file" => self.read_page(&path, args),
            "write_file" => return self.edit(&path, args, cancel, approve),
            _ => self.discover(&path, args, cancel),
        }?;
        if let Err(e) = self.check(cancel) {
            if name == "read_file" {
                self.discard_read(raw);
            }
            return Err(e);
        }
        if let Some(entries) = result["entries"].as_array() {
            for entry in entries {
                if let (Some(p), Some(rev)) = (entry["path"].as_str(), entry["revision"].as_str()) {
                    self.turn.entries.insert(p.into(), rev.into());
                }
            }
        }
        Ok(result)
    }

    fn read_page(&mut self, path: &Path, args: &Value) -> Result<Value> {
        let (bytes, info) = storage::read(path, SCAN)?;
        if args.get("revision").is_some_and(|v| v != &info.revision) {
            return Err(mismatch("read_file"));
        }
        let content = text(bytes)?;
        let mut start = args["offset"].as_u64().unwrap_or(0) as usize;
        let from = args["from_line"].as_u64().unwrap_or(1) as usize;
        if from > 1 {
            let (pos, _) = content
                .match_indices('\n')
                .nth(from - 2)
                .ok_or_else(|| Error::invalid("No lines at this position."))?;
            start = content[..=pos].chars().count();
        }
        let byte = if start == 0 {
            0
        } else {
            content
                .char_indices()
                .nth(start)
                .ok_or_else(|| {
                    Error::invalid(
                        "The file ends before that offset. An offset counts characters. To start at a line, use from_line.",
                    )
                })?
                .0
        };
        let mut room = self.budget.saturating_sub(204);
        let mut lines = args["lines"].as_u64().unwrap_or(u64::MAX);
        let mut end = byte;
        let mut offset = start;
        for ch in content[byte..].chars() {
            let width = if matches!(ch, '<' | '>') { 4 } else { 1 };
            if room < width || lines == 0 {
                break;
            }
            if ch == '\n' {
                lines -= 1;
            }
            room -= width;
            end += ch.len_utf8();
            offset += 1;
        }
        if byte == end && end < content.len() {
            return Err(Error::invalid("Insufficient room to deliver this page."));
        }
        let page = &content[byte..end];
        let line = content[..byte].bytes().filter(|&b| b == b'\n').count() + 1;
        let more = end < content.len();
        let label = self.label(path);
        let seen = self.turn.inspections.get(&label);
        if byte == 0 || seen.is_some_and(|s| s.end == byte && s.revision == info.revision) {
            self.turn.inspections.insert(
                label.clone(),
                Inspection {
                    revision: info.revision.clone(),
                    end,
                    message: self.turn.message,
                },
            );
        } else if seen.is_some_and(|s| s.revision != info.revision) {
            // A page from the middle shows the file as it is now, though not all of it.
            self.turn.inspections.insert(
                label.clone(),
                Inspection {
                    revision: info.revision.clone(),
                    end: 0,
                    message: self.turn.message,
                },
            );
        }
        let own = self
            .turn
            .created
            .get(&label)
            .is_some_and(|d| *d == digest(&content));
        let mut result = json!({"ok":true,"text":page,"path":label,"origin":"file",
            "note":page_note(&info.revision,offset,more,"read_file"),"revision":info.revision,
            "next_offset":offset,"truncated":more,"reference":format!("{label} · line {line} · revision {}",&info.revision[..12])});
        if self.in_tool_results(path) {
            result["persisted_output"] = json!(true);
        }
        if own {
            result["entries"] = json!([{"namespace":"local","source":"read_file","path":label,"revision":info.revision}]);
            result["prose"] = json!("");
        }
        Ok(result)
    }

    fn discover(&self, scope: &Path, args: &Value, cancel: &AtomicBool) -> Result<Value> {
        let mut rows = Rows {
            offset: args["offset"].as_u64().unwrap_or(0) as usize,
            ..Rows::default()
        };
        let query = args["query"].as_str().map(str::to_lowercase);
        rows.hash
            .update(json!([self.label(scope), query]).to_string());
        if let Some(q) = &query
            && let Ok((parent, leaf)) = split(scope)
            && !Dir::open(parent, false)?.metadata(leaf)?.dir
        {
            self.search(scope, q, &mut rows, cancel)?;
            return rows.finish(args);
        }
        let mut pending = vec![scope.to_path_buf()];
        while let Some(path) = pending.pop() {
            self.check(cancel)?;
            let dir = Dir::open(&path, false)?;
            let mut files = Vec::new();
            let mut dirs = Vec::new();
            let mut overflow = false;
            dir.visit(|name| {
                if cancel.load(Ordering::Relaxed) {
                    return false;
                }
                if files.len() + dirs.len() + pending.len() >= 100_000 {
                    overflow = true;
                    return false;
                }
                let Some(name) = name else { return true };
                if !trust::valid_name(name)
                    || name.chars().any(char::is_control)
                    || self.protected(&path.join(name))
                {
                    return true;
                }
                if let Ok(info) = dir.metadata(name) {
                    if info.dir {
                        dirs.push((name.to_owned(), info));
                    } else if info.regular {
                        files.push((name.to_owned(), info));
                    }
                }
                true
            })?;
            if overflow {
                return Err(Error::invalid(
                    "Folder too large. Choose a narrower search path.",
                ));
            }
            if let Some(q) = &query {
                dirs.sort_by(|a, b| a.0.cmp(&b.0));
                files.sort_by(|a, b| a.0.cmp(&b.0));
                for (name, _) in dirs.into_iter().rev() {
                    if !SKIP.contains(&name.as_str()) {
                        pending.push(path.join(name));
                    }
                }
                for (name, i) in files {
                    if i.size <= LIMIT as u64 && i.single {
                        self.search(&path.join(name), q, &mut rows, cancel)?;
                    }
                }
            } else {
                for group in [&mut dirs, &mut files] {
                    group.sort_by_cached_key(|(name, _)| (name.to_lowercase(), name.clone()));
                }
                for (name, i) in dirs.into_iter().chain(files) {
                    let label = self.label(&path.join(name));
                    let line = if i.dir {
                        format!("dir  {label}")
                    } else {
                        format!("file {label} ({})", size(i.size))
                    };
                    rows.add(&label, &i, line, None, self.budget);
                }
            }
        }
        rows.finish(args)
    }

    fn search(&self, path: &Path, query: &str, rows: &mut Rows, cancel: &AtomicBool) -> Result<()> {
        self.check(cancel)?;
        let Ok((raw, info)) = storage::read(path, LIMIT) else {
            return Ok(());
        };
        let Ok(content) = text(raw) else {
            return Ok(());
        };
        let label = self.label(path);
        for (idx, line) in content.lines().enumerate() {
            if idx % 1024 == 0 && cancel.load(Ordering::Relaxed) {
                return Err(Error::cancelled());
            }
            if line.to_lowercase().contains(query) {
                let excerpt: String = line.trim().chars().take(160).collect();
                rows.add(
                    &label,
                    &info,
                    format!("{label}:{}: {excerpt}", idx + 1),
                    Some(excerpt),
                    self.budget,
                );
            }
        }
        Ok(())
    }
}

fn copied_display(before: &str, after: &str) -> bool {
    if !(after.contains("&lt;") || after.contains("&gt;")) {
        return false;
    }
    let mut counts: HashMap<&str, i32> = HashMap::new();
    for line in before.lines() {
        *counts.entry(line).or_default() -= 1;
    }
    for line in after.lines() {
        *counts.entry(line).or_default() += 1;
    }
    counts
        .iter()
        .any(|(line, n)| *n < 0 && counts.get(inert(line).as_str()).is_some_and(|&n| n > 0))
}

fn normalized(args: &Value, path: &str, automatic: bool, before: Option<&str>) -> Result<Value> {
    let mut args = args.clone();
    args["path"] = json!(path);
    let append = args.as_object_mut().unwrap().remove("append");
    if let Some(flag) = append {
        if flag == true && args.get("mode").is_none() {
            args["mode"] = json!("append");
        }
        if (flag == true) != (args["mode"] == "append") {
            return Err(Error::invalid("Use mode=append alone to continue a file."));
        }
    }
    if args["mode"] != "edit" && args.get("find").is_some() {
        return Err(Error::invalid("Only an exact edit can use find."));
    }
    if automatic
        && args["mode"] == "edit"
        && before.is_some_and(|old| !old.is_empty() && args["find"] == old)
    {
        args["mode"] = json!("write");
        args.as_object_mut().unwrap().remove("find");
    }
    Ok(args)
}

/// A replacement of a file this long by less than half as many lines is questioned once.
const SHRINK_LINES: usize = 40;

/// Say why an edit fits nowhere, and where the text may be now: a formatter often moved it.
fn not_found(text: &str, find: &str) -> String {
    let first = find.lines().map(str::trim).find(|line| line.len() > 2);
    let near = first.and_then(|line| text.lines().position(|l| l.trim() == line));
    let near = near.map_or(String::new(), |i| {
        format!(" Its first line is at line {}.", i + 1)
    });
    format!(
        "Not written. The text in find is not in the file as it is now.{near} Read that part again and copy it exactly."
    )
}

struct Edit {
    target: PathBuf,
    chain: Vec<storage::Identity>,
    before: Option<(String, Info)>,
    after: String,
}

impl Edit {
    fn publish(&self, local: &Local, cancel: &AtomicBool) -> Result<()> {
        local.check(cancel)?;
        let (parent, leaf) = split(&self.target)?;
        if trust::chain(parent)? != self.chain {
            return Err(Error::stale());
        }
        let project = Dir::open(&local.root, false)?;
        #[cfg(unix)]
        project.lock_project()?;
        #[cfg(windows)]
        let _lock = project.lock_project()?;
        let dir = Dir::open(parent, true)?;
        let chain = trust::chain(parent)?;
        if !chain.starts_with(&self.chain) || chain.last() != Some(&dir.identity()?) {
            return Err(Error::stale());
        }
        let mode = self.before.as_ref().map_or(0o600, |(_, i)| i.mode);
        let staged = dir.stage(self.after.as_bytes(), mode, || {
            if cancel.load(Ordering::Relaxed) {
                return Err(std::io::ErrorKind::Interrupted.into());
            }
            Ok(())
        })?;
        if trust::chain(parent)? != chain {
            return Err(Error::stale());
        }
        if let Some((old, info)) = &self.before {
            let (data, current) = dir.read(leaf, LIMIT).map_err(|_| Error::stale())?;
            if current != *info || data != old.as_bytes() {
                return Err(Error::stale());
            }
        } else if absent(dir.metadata(leaf))?.is_some() {
            return Err(Error::stale());
        }
        local.check(cancel)?;
        staged.publish(leaf, self.before.is_some())?;
        if dir.sync().is_err()
            || !trust::chain(parent).is_ok_and(|c| c == chain)
            || !dir
                .read(leaf, LIMIT)
                .is_ok_and(|(data, _)| data == self.after.as_bytes())
        {
            return Err(Error::uncertain());
        }
        Ok(())
    }
}

impl Local {
    fn edit(
        &mut self,
        path: &Path,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        let label = self.label(path);
        if self.turn.refused.contains(&label)
            || self.turn.edit_denied
                && (self.mode != crate::Mode::Ask || self.editor || self.one_shot)
        {
            return Err(Error::denied(
                "An edit was refused. Leave the file unchanged.",
            ));
        }
        let (parent, _) = split(path)?;
        let chain = trust::chain(parent)?;
        let before = absent(storage::read(path, LIMIT))?
            .map(|(bytes, info)| text(bytes).map(|s| (s, info)))
            .transpose()?;
        let old = before.as_ref().map(|(s, _)| s.as_str());
        let automatic = !self.editor && (self.mode.automatic() || self.mode == crate::Mode::Auto);
        let mut normalized = normalized(args, &label, automatic, old)?;
        // Whoever read the file knows it exists, so a whole new text is meant to replace it.
        if automatic
            && normalized["mode"].as_str().unwrap_or("create") == "create"
            && let (Some((_, now)), Some(seen)) = (&before, self.turn.inspections.get(&label))
            && seen.revision == now.revision
        {
            normalized["mode"] = json!("write");
        }
        let mode = normalized["mode"].as_str().unwrap_or("create");
        let content = normalized["content"].as_str().unwrap();
        let reason = normalized["reason"].as_str().unwrap_or("");
        let own = old.is_some_and(|s| self.turn.created.get(&label) == Some(&digest(s)));
        let replace = old.is_some() && mode == "write";
        let mut known = own;
        let mut ready = !self.editor && own && matches!(mode, "append" | "edit");
        if !ready {
            let current = before.as_ref().map(|(_, i)| &i.revision);
            if let Some(seen) = self.turn.inspections.get(&label) {
                let current_read = Some(&seen.revision) == current;
                // A later search or listing shows the file as it is now as well.
                if !current_read && self.turn.entries.get(&label) != current {
                    return Err(Error::stale());
                }
                known = current_read && seen.end == old.unwrap_or("").len();
                if replace && !known && !self.mode.automatic() {
                    return Err(Error::new(
                        "stale",
                        "read_required",
                        "Only part of this file was read. Read the rest before replacing it, or change one part with mode=edit.",
                    ));
                }
                ready = known && seen.message < self.turn.message;
            } else if let Some(rev) = self.turn.entries.get(&label)
                && Some(rev) != current
            {
                return Err(Error::stale());
            }
        }
        if before.as_ref().is_some_and(|(_, i)| i.mode & 0o222 == 0) {
            return Err(Error::invalid("File is read-only."));
        }
        let mut after = match (old, mode) {
            (None, "create" | "write") => content.to_owned(),
            (None, _) => return Err(Error::invalid("Read an existing file first.")),
            (Some(_), "create") => {
                return Err(Error::invalid(
                    "File exists. Read it first. Then replace it with mode=write, or change one part with mode=edit.",
                ));
            }
            (Some(s), "restore") if content.is_empty() => self.journal.restore(&label, s)?,
            (Some(s), "append") => {
                // Sections rarely end with a line break. Two joined on one line can change the code.
                let split =
                    !s.is_empty() && !s.ends_with('\n') && content.trim_end().contains('\n');
                let gap = if split && !content.starts_with('\n') {
                    "\n"
                } else {
                    ""
                };
                format!("{s}{gap}{content}")
            }
            (Some(s), "write") if automatic || !reason.trim().is_empty() => {
                if copied_display(s, content) {
                    return Err(Error::invalid(
                        "A line matches escaped display text. Use literal angle brackets or an exact edit.",
                    ));
                }
                let (lines, kept) = (s.lines().count(), content.lines().count());
                if automatic
                    && lines >= SHRINK_LINES
                    && kept * 2 < lines
                    && self.turn.shrunk.insert(label.clone())
                {
                    return Err(Error::invalid(&format!(
                        "Not written. This would replace {lines} lines with {kept}. To change a part use mode=edit, to add to the end use mode=append. If the whole file really shrinks to this, send it again."
                    )));
                }
                content.to_owned()
            }
            (Some(s), "edit") => {
                let find = normalized["find"].as_str().unwrap_or("");
                match s.matches(find).count() {
                    _ if find.is_empty() || find == s => {}
                    0 => return Err(Error::invalid(&not_found(s, find))),
                    1 => {}
                    n => {
                        return Err(Error::invalid(&format!(
                            "Not written. The text in find is in the file {n} times. Include lines around it so that it fits one place."
                        )));
                    }
                }
                if find.is_empty() || find == s || s.find(find) != s.rfind(find) {
                    return Err(Error::invalid(
                        "Use one unique exact find smaller than the file. For replacement use mode=write with a reason and review.",
                    ));
                }
                let (prefix, suffix) = s.split_once(find).unwrap();
                let repeats_lines = (!prefix.trim().is_empty()
                    && (prefix.contains('\n') || find.starts_with('\n')))
                    || (!suffix.trim().is_empty()
                        && (suffix.contains('\n') || find.ends_with('\n')));
                let suffix = suffix.trim_end();
                let candidate = content.trim_end();
                if repeats_lines
                    && candidate.starts_with(prefix)
                    && candidate.ends_with(suffix)
                    && candidate.len() >= prefix.len() + suffix.len()
                {
                    return Err(Error::invalid(
                        const { TEXTS.at("edit").at("repeats_file").words() },
                    ));
                }
                s.replacen(find, content, 1)
            }
            _ => {
                return Err(Error::invalid(
                    "A replacement needs a reason. Restore takes empty content.",
                ));
            }
        };
        // The model's tool calls lose the last line break. Text files end with one unless this file never did.
        if mode != "restore"
            && after.contains('\n')
            && !after.ends_with('\n')
            && old.is_none_or(|s| s.ends_with('\n'))
        {
            after.push('\n');
        }
        if after.len() > LIMIT || after.contains('\0') {
            return Err(Error::invalid(
                "Choose UTF-8 text within the 256 KiB write limit.",
            ));
        }
        if old == Some(&after) {
            return Err(Error::new("stale", "stale", "Already matches. No change."));
        }
        if self.one_shot && self.mode == crate::Mode::Ask && replace {
            self.turn.refused.insert(label);
            return Err(Error::blocked(
                "review_required",
                "Replacement needs interactive diff review. Leave this file unchanged.",
            ));
        }
        let review = self.editor || self.mode == crate::Mode::Ask && !self.one_shot;
        let needs_read = old.is_some()
            && !ready
            && (self.editor && !replace
                || !self.editor
                    && !review
                    && !self.mode.unrestricted()
                    && !(replace && self.mode.automatic()));
        if needs_read {
            return Err(Error::new(
                "stale",
                "read_required",
                "Read the whole current file before editing.",
            ));
        }
        let append = mode == "append";
        let description = format!("Edit local {label:?} ({} bytes) {reason:?}", after.len());
        normalized.as_object_mut().unwrap().remove("reason");
        let key = action_hash("write_file", &normalized);
        self.journal.ready(Some(&key), &label)?;
        if (review || self.turn.review_automatic)
            && approve(
                json!({"kind":"edit","text":description,"path":label,"old":old,"new":after,
            "mode":normalized["mode"].as_str().unwrap_or("create"),"choices":["once","deny"]}),
            ) != "once"
        {
            self.turn.refused.insert(label);
            return Err(Error::denied(
                "Local edit refused. Leave the file unchanged.",
            ));
        }
        self.check(cancel)?;
        self.journal
            .begin("write_file", &key, &label, old, Some(&after))?;
        let edit = Edit {
            target: path.into(),
            chain,
            before,
            after,
        };
        let result = edit.publish(self, cancel);
        let uncertain = result.as_ref().is_err_and(|e| e.category == "uncertain");
        let status = if uncertain {
            "uncertain"
        } else if result.is_ok() {
            "ok"
        } else {
            "failed"
        };
        if self.journal.finish(status, &[], false).is_err() && (result.is_ok() || uncertain) {
            return Err(Error::uncertain());
        }
        result?;
        if own || edit.before.is_none() {
            self.turn.created.insert(label.clone(), digest(&edit.after));
        }
        // Its own write is no change by someone else: the next one starts from here.
        let known = known || replace || edit.before.is_none();
        self.turn.entries.remove(&label);
        self.turn.inspections.remove(&label);
        if !self.editor
            && let Ok((data, info)) = storage::read(path, LIMIT)
            && data == edit.after.as_bytes()
        {
            self.turn.inspections.insert(
                label.clone(),
                Inspection {
                    revision: info.revision,
                    end: if known { data.len() } else { 0 },
                    message: 0,
                },
            );
        }
        let bytes = edit.after.len();
        let note = if append || edit.before.is_none() {
            r#"To continue use the same path, "mode":"append" and only the next content. Omit find and revision."#
        } else {
            ""
        };
        let old = edit.before.map_or_else(String::new, |(s, _)| s);
        Ok(
            json!({"ok":true,"text":format!("Wrote local {label} ({bytes} bytes)."),"path":label,"bytes":bytes,
            "note":note,"acted":true,"changes":1,"changed":[label],"change":[old,edit.after]}),
        )
    }
}
