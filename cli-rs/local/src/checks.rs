use crate::{
    Error, Local, Mode, Result, action_hash, credential_input, digest,
    files::SKIP,
    process::{Stage, Way},
    storage::{self, Dir},
    tasks, trust,
};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Component, Path},
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};

/// Why `parse` cannot split a check into direct commands: only a shell can run it.
fn shell_only() -> Error {
    Error::new(
        "invalid",
        "shell_only",
        "mode=check takes direct commands, alone or joined with &&.",
    )
}

/// Whether a command given as a check runs only in a shell.
pub(crate) fn needs_shell(script: &str) -> bool {
    parse(script, true).is_err_and(|error| error.reason == "shell_only")
}

/// Whether a first word is no program: a change to the shell itself, or a variable set for what follows.
fn shell_word(word: &str) -> bool {
    const BUILT_IN: [&str; 14] = [
        "cd", "export", "source", ".", "set", "unset", "eval", "alias", "ulimit", "umask", "wait",
        "pushd", "popd", "shopt",
    ];
    let sets = word.split_once('=').is_some_and(|(name, _)| {
        !name.starts_with(|c: char| c.is_ascii_digit())
            && !name.is_empty()
            && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    });
    sets || BUILT_IN.contains(&word)
}

fn check_words(words: &[String], check: bool) -> Result<()> {
    if check && words.first().is_some_and(|word| shell_word(word)) {
        return Err(shell_only());
    }
    for word in words {
        let name = word
            .rsplit(['\\', '/'])
            .next()
            .unwrap_or_default()
            .to_ascii_lowercase();
        let exe = name.strip_suffix(".exe").unwrap_or(&name);
        if matches!(exe, "killall" | "pkill") {
            return Err(Error::invalid(
                "Do not stop processes by name. Use only the PID recorded at launch.",
            ));
        }
        if check
            && (matches!(
                exe,
                "sh" | "bash"
                    | "zsh"
                    | "cmd"
                    | "powershell"
                    | "pwsh"
                    | "fish"
                    | "dash"
                    | "ash"
                    | "ksh"
                    | "csh"
                    | "tcsh"
                    | "busybox"
            ) || exe.ends_with(".bat")
                || exe.ends_with(".cmd"))
        {
            return Err(shell_only());
        }
        if !matches!(exe, "env" | "command" | "sudo" | "exec" | "!" | "nohup")
            && !word.starts_with('-')
            && !word.contains('=')
        {
            break;
        }
    }
    Ok(())
}

fn parse(script: &str, check: bool) -> Result<Vec<Stage>> {
    if script.trim().is_empty() || script.contains('\0') {
        return Err(Error::invalid("A command needs an executable."));
    }
    if check && script.contains(['$', '\n', '\r', '\x60']) {
        return Err(shell_only());
    }
    let mut stages = Vec::new();
    let mut args = Vec::new();
    let mut buf = String::new();
    let mut started = false;
    let mut quote = None;
    let mut chars = script.chars().peekable();
    while let Some(ch) = chars.next() {
        if quote == Some(ch) {
            quote = None;
            continue;
        }
        if quote.is_none() && matches!(ch, '\'' | '"') {
            quote = Some(ch);
            started = true;
            continue;
        }
        if ch == '\\' && quote != Some('\'') && (!cfg!(windows) || chars.peek() == Some(&'"')) {
            started = true;
            if quote == Some('"') && !matches!(chars.peek(), Some('\\' | '"' | '$' | '\x60')) {
                buf.push(ch);
                continue;
            }
            if let Some(next) = chars.next() {
                buf.push(next);
                continue;
            }
            if check {
                return Err(shell_only());
            }
            break;
        }
        // Names to fill in and the home folder: passed on as they are, no program would find them.
        if check && quote.is_none() && (matches!(ch, '*' | '?') || ch == '~' && !started) {
            return Err(shell_only());
        }
        let control = "|;&<>\n()".contains(ch);
        if quote.is_some() || !control && !ch.is_whitespace() {
            buf.push(ch);
            started = true;
            continue;
        }
        if started {
            args.push(std::mem::take(&mut buf));
            started = false;
        }
        if !control {
            continue;
        }
        if check {
            if ch != '&' || chars.next() != Some('&') || args.first().is_none_or(String::is_empty) {
                return Err(shell_only());
            }
            check_words(&args, true)?;
            stages.push(Stage::Direct(std::mem::take(&mut args)));
        } else {
            check_words(&args, false)?;
            args.clear();
        }
    }
    if started {
        args.push(buf);
    }
    check_words(&args, check)?;
    if check {
        if quote.is_some() || args.first().is_none_or(String::is_empty) {
            return Err(shell_only());
        }
        stages.push(Stage::Direct(args));
    } else {
        stages.push(Stage::Shell(script.to_owned()));
    }
    Ok(stages)
}

#[derive(Default)]
pub(crate) struct Inventory {
    pages: BTreeMap<String, (storage::Identity, u64)>,
    pub(crate) files: BTreeMap<String, String>,
    pub(crate) incomplete: bool,
    cut: bool,
}

impl Inventory {
    fn key(&self) -> String {
        digest(serde_json::to_vec(&(&self.files, self.incomplete)).unwrap())
    }
    fn diff(&self, other: &Self) -> (Vec<String>, bool) {
        let paths = self
            .files
            .keys()
            .chain(other.files.keys())
            .collect::<BTreeSet<_>>();
        let changed: Vec<_> = paths
            .into_iter()
            .filter(|path| {
                let old = self.files.get(*path);
                let new = other.files.get(*path);
                old != new && (!(self.cut || other.cut) || old.is_some() && new.is_some())
            })
            .cloned()
            .collect();
        let gaps = self.incomplete || other.incomplete || changed.len() > 50;
        (changed, gaps)
    }
}

impl Local {
    pub(crate) fn inventory(&self, cancel: &AtomicBool) -> Inventory {
        let mut inv = Inventory::default();
        let deadline = Instant::now() + Duration::from_millis(400);
        let mut pending = vec![self.root.clone()];
        let mut count = 0;
        let done = || Instant::now() >= deadline || cancel.load(Ordering::Relaxed);
        while let Some(folder) = pending.pop() {
            if done() {
                inv.cut = true;
                break;
            }
            let Ok(dir) = Dir::open(&folder, false) else {
                inv.incomplete = true;
                continue;
            };
            let result = dir.visit(|name| {
                if done() || count >= 10000 {
                    inv.cut = true;
                    return false;
                }
                count += 1;
                let Some(name) = name else {
                    inv.incomplete = true;
                    return true;
                };
                let path = folder.join(name);
                if SKIP.contains(&name) || self.protected(&path) || !trust::valid_name(name) {
                    inv.incomplete = true;
                    return true;
                }
                if let Ok(i) = dir.metadata(name) {
                    if i.dir {
                        pending.push(path);
                    } else {
                        inv.incomplete |= !i.regular;
                        if name == "index.html" && i.regular {
                            inv.pages
                                .insert(self.label(&path).replace('\\', "/"), (i.id, i.size));
                        }
                        inv.files.insert(self.label(&path), i.revision);
                    }
                } else {
                    inv.incomplete = true;
                }
                true
            });
            if result.is_err() {
                inv.incomplete = true;
            }
            if inv.cut {
                break;
            }
        }
        inv.incomplete |= inv.cut;
        inv
    }

    pub(crate) fn refresh_checks(&mut self) {
        let checks = self.journal.checks();
        if checks.iter().any(|v| v["status"] == "verified") {
            let current = if self.allowed() {
                self.inventory(&AtomicBool::new(false)).key()
            } else {
                String::new()
            };
            if checks
                .iter()
                .any(|v| v["status"] == "verified" && v["source"] != current)
            {
                self.journal.invalidate();
            }
        }
    }

    fn operand(&self, arg: &str) -> bool {
        if arg.starts_with('-') || arg.split('/').any(|p| p.starts_with('.')) {
            return false;
        }
        let mut path = self.root.clone();
        for part in Path::new(arg).components() {
            let Component::Normal(name) = part else {
                return false;
            };
            path.push(name);
            if self.protected(&path) {
                return false;
            }
            match path.symlink_metadata() {
                Ok(m) if m.is_symlink() || !m.is_dir() && !m.is_file() => return false,
                Ok(m)
                    if m.is_file()
                        && !storage::split(&path)
                            .and_then(|(p, n)| Dir::open(p, false)?.metadata(n))
                            .is_ok_and(|i| i.single) =>
                {
                    return false;
                }
                Ok(_) => {}
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                _ => return false,
            }
        }
        true
    }

    /// Use the same validated command and operands as dispatch, without executing it.
    pub fn automatic_file_command(&self, args: &Value) -> bool {
        self.mode == Mode::Auto
            && args["mode"] != "check"
            && args["command"]
                .as_str()
                .and_then(|script| self.simple(script))
                .is_some_and(|(_, writes)| writes)
    }

    fn simple(&self, script: &str) -> Option<(Stage, bool)> {
        if self.editor
            || !script
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_./ -".contains(&b))
        {
            return None;
        }
        let mut words = script.split_whitespace();
        let name = words.next()?;
        let args: Vec<_> = words.collect();
        let read = if cfg!(windows) {
            matches!(name, "dir" | "type")
        } else {
            matches!(name, "pwd" | "ls" | "cat" | "head" | "tail" | "wc")
        };
        let write = if cfg!(windows) {
            matches!(name, "mkdir" | "md" | "copy" | "move")
        } else {
            matches!(name, "mkdir" | "touch" | "mv" | "cp" | "rm" | "rmdir")
        };
        if !(read || write && self.mode == Mode::Auto)
            || args.is_empty() && !matches!(name, "pwd" | "ls" | "dir")
            || !args.iter().all(|a| self.operand(a))
        {
            return None;
        }
        if matches!(name, "mv" | "cp" | "move" | "copy")
            && (args.len() != 2 || self.root.join(args[1]).is_dir())
        {
            return None;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let exec = |dir: std::path::PathBuf| {
                let path = self.root.join(dir).join(name);
                let m = path.metadata().ok()?;
                (m.is_file() && m.mode() & 0o111 != 0).then_some((path, (m.dev(), m.ino())))
            };
            let (_, resolved) = std::env::split_paths(&std::env::var_os("PATH")?).find_map(exec)?;
            let (path, system) = ["/bin", "/usr/bin"]
                .into_iter()
                .map(Into::into)
                .find_map(exec)?;
            if resolved != system {
                return None;
            }
            let mut argv = vec![path.to_str()?.into()];
            argv.extend(args.into_iter().map(String::from));
            Some((Stage::Direct(argv), write))
        }
        #[cfg(windows)]
        {
            if !args.iter().all(|arg| arg.split('/').all(trust::valid_name)) {
                return None;
            }
            Some((Stage::Shell(script.into()), write))
        }
    }

    #[cfg(target_os = "linux")]
    fn serves_no_more(&self) -> Option<String> {
        let rules = self.confinement.as_ref().filter(|_| self.keeps);
        rules.map_or_else(
            || Some("Not started. No port of a command can be opened here.".into()),
            |rules| rules.serves_no_more(),
        )
    }
    #[cfg(not(target_os = "linux"))]
    fn serves_no_more(&self) -> Option<String> {
        Some("Not started. No port of a command can be opened here.".into())
    }

    pub(crate) fn command(
        &mut self,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        let script = args["command"].as_str().unwrap();
        let check = args["mode"] == "check";
        let mode = if check { "check" } else { "shell" };
        let key = action_hash("run_command", args);
        if self.turn.edit_denied {
            if check {
                self.journal.blocked(&key);
            }
            return Err(Error::new(
                "denied",
                "edit_denied",
                "An edit was denied. Commands and checks are blocked for this request.",
            ));
        }
        let private = !check && credential_input(script);
        let needs_preview =
            !self.mode.automatic() && (!self.commands || self.turn.review_automatic);
        if (check || self.editor || needs_preview) && credential_input(script) {
            return Err(Error::blocked(
                "credential_input",
                "Keep passwords out of commands.",
            ));
        }
        let mut stages = parse(script, check)?;
        let port = args["port"].as_u64().and_then(|it| u16::try_from(it).ok());
        if port.is_some()
            && let Some(why) = self.serves_no_more()
        {
            return Err(Error::blocked("port", &why));
        }
        // Who asks for a port wants the server to go on.
        let background = (args["background"] == true || port.is_some()) && self.keeps;
        let watch = args["watch"].as_str().map(tasks::pattern).transpose()?;
        if background && let Some(why) = self.tasks().full() {
            return Err(Error::blocked("background_full", &why));
        }
        let asked = args["timeout_s"].as_u64().map(Duration::from_secs);
        let way = Way {
            script,
            background,
            watch: watch.as_ref(),
            private,
            limit: asked.unwrap_or(self.timeout).min(self.longest),
            port,
        };
        let mut simple = false;
        if needs_preview {
            let mut review_write = false;
            if !check && let Some((stage, writes)) = self.simple(script) {
                stages = vec![stage];
                simple = true;
                review_write = writes && self.turn.review_automatic;
            }
            if !simple || review_write {
                let choices = if self.editor || self.turn.review_automatic {
                    vec!["once", "deny"]
                } else {
                    vec!["once", "session", "deny"]
                };
                let answer = approve(
                    json!({"kind":"command","text":format!("Run local {mode} {script:?} outside a sandbox{}?", if background {" and in the background"} else {""}),"mode":mode,"command":script,"choices":choices}),
                );
                self.check(cancel)?;
                if answer == "session" && !self.editor && !self.turn.review_automatic {
                    self.commands = true;
                } else if answer != "once" {
                    if review_write {
                        self.turn.edit_denied = true;
                    }
                    if check {
                        self.journal.blocked(&key);
                    }
                    return Err(Error::denied("Command refused. Do not work around it."));
                }
            }
        }
        self.check(cancel)?;
        let old = self.inventory(cancel);
        let intent = if check {
            digest(format!("{key}{}", old.key()))
        } else {
            key.clone()
        };
        self.check(cancel)?;
        // A record that cannot be written is no reason not to work.
        let recorded = self.journal.begin_command(&intent);
        if let Err(e) = self.check(cancel) {
            if recorded {
                let _ = self.journal.finish("withheld", &[], false);
            }
            return Err(e);
        }
        if simple {
            let Some((stage, _)) = self.simple(script) else {
                if recorded {
                    let _ = self.journal.finish("withheld", &[], false);
                }
                return Err(Error::stale());
            };
            stages = vec![stage];
        }
        let mut result = self.run_stages(&stages, way, cancel);
        self.turn
            .printed
            .extend(result["text"].as_str().map(str::to_owned));
        let new = if self.allowed() {
            self.inventory(&AtomicBool::new(false))
        } else {
            Inventory {
                pages: BTreeMap::new(),
                incomplete: true,
                cut: true,
                ..Default::default()
            }
        };
        let (changed, gaps) = old.diff(&new);
        let status = if result["uncertain"] == true {
            "uncertain"
        } else if result["ok"] == true {
            // One that goes on in the background may still change files: it began, and that is recorded.
            "ok"
        } else if result["dispatched"] == true || result["reason"] == "launch_failed" {
            "failed"
        } else {
            "withheld"
        };
        let moved = result["task"].is_string();
        let (kind, verdict) = if !check || moved {
            ("shell", "unverified")
        } else if status == "ok" {
            ("exit", "verified")
        } else if result["exit_code"].is_number() || result["reason"] == "launch_failed" {
            ("exit", "failed")
        } else {
            ("exit", "blocked")
        };
        let actual = result["exit_code"]
            .as_i64()
            .map_or_else(|| "None".into(), |x| x.to_string());
        self.journal
            .observe(&key, kind, verdict, &actual, &new.key());
        if recorded {
            let _ = self.journal.finish(status, &changed, gaps);
        }
        let mut note = vec![];
        if result["truncated"] == true {
            note.push("Output truncated.".to_owned());
        }
        if !changed.is_empty() {
            let s = if changed.len() == 1 { "" } else { "s" };
            note.push(format!("{} project change{s} observed.", changed.len()));
        }
        if check && status == "ok" && !old.cut && !new.cut {
            let builds: Vec<_> = new
                .pages
                .iter()
                .filter(|(path, identity)| old.pages.get(*path) != Some(*identity))
                .filter_map(|(path, _)| path.strip_suffix("/index.html"))
                .collect();
            result["builds"] = json!(builds);
        }
        note.extend(result["note"].as_str().map(str::to_owned));
        result["note"] = json!(note.join(" "));
        result["changes"] = json!(changed.len());
        result["changed"] = json!(&changed[..changed.len().min(50)]);
        result["incomplete"] = json!(gaps);
        Ok(result)
    }
}
