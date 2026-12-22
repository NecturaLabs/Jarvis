//! The task list, the linter and the last look over the work, before an answer is final.
use super::*;

/// Steps of work in a row before the model is shown its unchanged task list.
pub(super) const STALE_LIST: usize = 2;

impl Turn {
    /// Follow whether the code written so far has been through a linter.
    pub(super) fn note_lint(&mut self, name: &str, args: &Value, result: &Value) {
        static CODE: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
            regex::Regex::new(r"(?i)\.(?:[cm]?[jt]sx?|css|scss|svelte|astro|vue|pyi?|rs|go|java|kts?|swift|c|cc|cpp|h|hpp|cs|rb|php|lua|dart|sh|bash)$").unwrap()
        });
        static LINTER: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
            regex::Regex::new(r"(?i)\b(?:lint|\w+-?lint|biome|eslint|flake8|ruff|clippy|shellcheck|clang-tidy|rubocop|phpstan|detekt|go vet|dart analyze|dotnet format|check\.sh|run check|make check|pre-commit)\b").unwrap()
        });
        static SETUP: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
            regex::Regex::new(r"(?i)\b(?:add|install|remove|uninstall|clone|create|init|lint\.py)\b|^\s*(?:cat|ls|rm|cp|mv|mkdir|head|tail|grep|sed|echo|git)\b").unwrap()
        });
        match name {
            "write_file" if result["ok"] == true => {
                let path = args["path"].as_str().unwrap_or_default().trim();
                if CODE.is_match(path) {
                    self.unlinted = true;
                    self.lint_moved = true;
                    self.code_files.insert(path.to_owned());
                }
            }
            "run_command" => {
                self.commanded |= result["started"] == true;
                let command = args["command"].as_str().unwrap_or_default();
                let ran = command
                    .split(['&', '|', ';', '\n'])
                    .any(|part| LINTER.is_match(part) && !SETUP.is_match(part));
                if ran && result["category"] == "denied" {
                    self.lint_asks = 3;
                } else if ran {
                    self.lint_moved = true;
                    // After a pipe or a semicolon the exit code belongs to another program. Exit 3
                    // from the shared check script means it passed with a tool missing.
                    if !command.contains(['|', ';'])
                        && matches!(result["exit_code"].as_i64(), Some(0 | 3))
                    {
                        self.unlinted = false;
                    }
                }
            }
            _ => {}
        }
    }
    /// Show the model its own task list again when it has worked on without updating it.
    pub(super) fn stale_list(
        &mut self,
        name: &str,
        last: bool,
        conv: &Conversation,
    ) -> Option<String> {
        if name == "todo_write" {
            self.since_list = 0;
        } else if matches!(name, "write_file" | "run_command") || last && self.since_list > 0 {
            // Reading after a change is often the start of the next task.
            self.since_list += 1;
        }
        if !last || self.since_list < STALE_LIST {
            return None;
        }
        let entries = match &self.plan_entries {
            Some(entries) => entries.as_slice(),
            None => conv.data["plan"].as_array()?,
        };
        if entries.iter().all(|row| row["status"] == "completed") {
            return None;
        }
        self.since_list = 0;
        Some(format!(
            "(Automatic reminder, not from the user. Do not mention it.) The user is watching your task list, which still says:\n{}\nCompare it with the work done so far. If any status is behind, include todo_write with every task in your next response, along with your next call. If the list no longer applies, send it empty.",
            conversation::task_lines(entries).join("\n")
        ))
    }
    pub(super) fn plan(&mut self, args: &Value, ui: &mut dyn Interaction) -> Result<Value> {
        // Match the default string limit and one_line in operations.py.
        const MAX_CONTENT: usize = 200;
        static HIDDEN: std::sync::LazyLock<regex::Regex> =
            std::sync::LazyLock::new(|| regex::Regex::new(r"[\p{C}\p{Z}]+").unwrap());
        let mut entries = args["todos"].as_array().context("Missing tasks")?.clone();
        let mut active = false;
        let mut done = 0;
        for row in &mut entries {
            let Some(content) = row["content"].as_str() else {
                return Ok(denial("invalid_tasks"));
            };
            if content.chars().count() > MAX_CONTENT {
                return Ok(denial("invalid_tasks"));
            }
            let line = HIDDEN.replace_all(content, " ");
            if line.trim().is_empty() {
                return Ok(denial("invalid_tasks"));
            }
            row["content"] = json!(line.trim());
            match row["status"].as_str() {
                Some("completed") => done += 1,
                Some("in_progress") if !active => active = true,
                Some("pending") => {}
                _ => return Ok(denial("invalid_tasks")),
            }
        }
        self.pending = entries.len() - done;
        self.plan_entries = Some(entries.clone());
        self.activity.push(json!({"plan":entries}));
        ui.emit(json!({"type":"plan","entries":entries}));
        let label = if entries.is_empty() {
            "Plan cleared".to_string()
        } else {
            format!("{done}/{} complete", entries.len())
        };
        Ok(json!({"ok":true,"text":label}))
    }
    pub(super) fn rehydration(&self, conv: &Conversation) -> String {
        let mut sections = Vec::new();
        // A list an earlier request left is not this one's work.
        if let Some(entries) = self.plan_entries.as_deref().filter(|v| !v.is_empty()) {
            let lines = conversation::task_lines(entries);
            if !lines.is_empty() {
                sections.push(format!("Active tasks:\n{}", lines.join("\n")));
            }
        }
        let mut files: Vec<String> = conv.data["touched"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| v.as_str().map(str::to_owned))
            .collect();
        for path in &self.touched {
            files.retain(|existing| existing != path);
            files.push(path.clone());
        }
        if !files.is_empty() {
            sections.push(format!(
                "Files written in this chat: {}",
                files[files.len().saturating_sub(conversation::MAX_FILES)..].join(", ")
            ));
        }
        sections.join("\n\n")
    }
    pub(super) fn tasks_due(&self) -> bool {
        self.pending > 0 && !self.reminded && self.reminders < 5
    }
    pub(super) fn lint_due(&self) -> bool {
        !self.tasks_due()
            && !self.inspection_only
            && self.unlinted
            && self.lint_moved
            && self.lint_asks < 3
    }
    pub(super) fn carry_on(
        &mut self,
        text: &str,
        explicit: Option<&str>,
        last: bool,
        messages: &mut Vec<Value>,
    ) -> bool {
        // A question with choices waits for the user.
        if last || self.report_only() || self.stop.is_some() || asks(text) {
            return false;
        }
        let tasks = self.tasks_due();
        // Open tasks come first. Checking half-finished work would only have to be repeated.
        let work = !tasks && !self.inspection_only;
        let lint = self.lint_due();
        let large = self.code_files.len() >= 3
            || !self.code_files.is_empty()
                && self
                    .plan_entries
                    .as_ref()
                    .is_some_and(|rows| rows.len() > 1);
        let review = work && large && !self.reviewed;
        if !tasks && !lint && !review {
            return false;
        }
        let mut notes = Vec::new();
        if tasks {
            self.reminded = true;
            self.reminders += 1;
            notes.push(format!(
                "Open tasks remaining: {}. The user still sees them as open. If they are done and checked, \
                 mark them completed with todo_write. Otherwise continue authorized work with the next tool call. \
                 Respect refusals. If blocked, report what remains and why. Ask only for a decision or information you need.",
                self.pending
            ));
        }
        if lint {
            self.lint_asks += 1;
            self.lint_moved = false;
            // Far below the request, the model overlooked what it rules out. So the words come again.
            let asked = messages.get(1).and_then(|m| m["content"].as_str());
            let asked = cut(asked.unwrap_or_default(), 600);
            notes.push(format!(
                "(Automatic reminder, not from the user. Do not mention it.) You changed code in this request and no linter has passed on it since. \
                 The user asked: \"{asked}\" If that says not to run commands or not to check, call no tool: give your answer again and say the code was not linted. \
                 Otherwise run the project's formatter and automatic fixes first, then its linter and type check, without a pipe that hides the exit code. Fix every finding that is left at its cause, minor ones too, all in one step. If you started this project and it has no linter, \
                 read the linting guide and add it. If no linter can run, answer and say the code was not linted."
            ));
        }
        messages.push(match explicit {
            Some(uid) => json!({"role":"tool","tool_call_id":uid,"content":ANSWER_RECORDED}),
            None => json!({"role":"assistant","content":text}),
        });
        if review {
            self.reviewed = true;
            notes.push(
                "(Automatic reminder, not from the user. Do not mention it.) Audit your work before you answer, as a strict reviewer who did not write it. \
                 Read the user's request again and check each part of it against the files as they are now, not as you remember them. \
                 Look for wrong or missing behavior, unhandled errors, edge cases, security problems, code used nowhere, leftovers of yours, \
                 rules without a test you saw fail first, and anything you are about to claim without having seen it work. Fix every finding in what you made, then run the checks again, unless the user told you not to run commands. \
                 Problems in the user's own code outside this request you only mention. If you find nothing, answer."
                    .to_owned(),
            );
        }
        messages.push(json!({"role":"user","content":notes.join("\n\n")}));
        true
    }
}
