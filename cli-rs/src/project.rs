//! Fixed, cancellable status probes for a trusted interactive project.
use regex::Regex;
use serde_json::{Value, json};
use std::{
    cell::RefCell,
    env,
    io::{Read, Seek},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{
        LazyLock,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Debug, PartialEq)]
enum Tool {
    Git,
    Gh,
}

fn binary(tool: Tool, folder: &Path) -> Option<PathBuf> {
    // A project, its virtual environment and shell aliases must not supply these tools.
    #[cfg(unix)]
    let candidates = [
        "/usr/bin",
        "/usr/local/bin",
        "/opt/homebrew/bin",
        "/opt/local/bin",
    ]
    .into_iter()
    .map(|dir| Path::new(dir).join(if tool == Tool::Git { "git" } else { "gh" }));
    #[cfg(windows)]
    let candidates = ["ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"]
        .into_iter()
        .filter_map(env::var_os)
        .map(|dir| {
            PathBuf::from(dir).join(if tool == Tool::Git {
                "Git/cmd/git.exe"
            } else {
                "GitHub CLI/gh.exe"
            })
        });
    candidates
        .filter(|path| path.is_absolute() && !path.starts_with(folder))
        .filter_map(|path| path.canonicalize().ok())
        .find(|path| path.is_file() && !path.starts_with(folder))
}

fn command(tool: Tool, folder: &Path) -> Option<Command> {
    let path = binary(tool, folder)?;
    let dir = path.parent()?;
    let mut cmd = Command::new(&path);
    cmd.env_clear().current_dir(dir).env("PATH", dir);
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
        cmd.env("SystemRoot", env::var_os("SystemRoot")?);
    }
    match tool {
        Tool::Git => {
            cmd.arg("-C")
                .arg(folder)
                .args(["--no-pager", "-c", "core.fsmonitor=false"])
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env(
                    "GIT_CONFIG_GLOBAL",
                    if cfg!(windows) { "NUL" } else { "/dev/null" },
                )
                .env("GIT_OPTIONAL_LOCKS", "0")
                .env("GIT_TERMINAL_PROMPT", "0")
                .env("GIT_NO_LAZY_FETCH", "1")
                .env("GIT_ALLOW_PROTOCOL", "");
        }
        Tool::Gh => {
            // Keep the user's GitHub CLI login. Never inherit repo, host, proxy or pager overrides.
            for key in [
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "XDG_CONFIG_HOME",
                "GH_CONFIG_DIR",
            ] {
                if let Some(path) = env::var_os(key).map(PathBuf::from)
                    && path.is_absolute()
                    && let Ok(real) = path.canonicalize()
                    && !real.starts_with(folder)
                {
                    cmd.env(key, real);
                }
            }
            for key in ["DBUS_SESSION_BUS_ADDRESS", "GH_TOKEN", "GITHUB_TOKEN"] {
                if let Some(value) = env::var_os(key) {
                    cmd.env(key, value);
                }
            }
            cmd.env("GH_HOST", "github.com")
                .env("GH_PROMPT_DISABLED", "1")
                .env("GH_NO_UPDATE_NOTIFIER", "1")
                .env("GH_NO_EXTENSION_UPDATE_NOTIFIER", "1")
                .env("GH_PAGER", "");
        }
    }
    Some(cmd)
}

// A descendant inheriting stdout cannot hold us waiting for EOF on a pipe.
fn collect(cmd: &mut Command, cancel: &AtomicBool, timeout: Duration) -> Option<String> {
    const LIMIT: u64 = 256 * 1024;
    let mut sink = tempfile::tempfile().ok()?;
    cmd.stdin(Stdio::null())
        .stdout(sink.try_clone().ok()?)
        .stderr(Stdio::null());
    if cancel.load(Ordering::Acquire) {
        return None;
    }
    let mut child = cmd.spawn().ok()?;
    let start = Instant::now();
    while !cancel.load(Ordering::Acquire)
        && start.elapsed() < timeout
        && sink.metadata().is_ok_and(|meta| meta.len() <= LIMIT)
    {
        match child.try_wait() {
            Ok(Some(status)) => {
                if !status.success() {
                    return None;
                }
                let mut buf = String::new();
                sink.rewind().ok()?;
                sink.take(LIMIT + 1).read_to_string(&mut buf).ok()?;
                return (buf.len() as u64 <= LIMIT)
                    .then(|| buf.trim_end_matches(['\r', '\n']).to_owned());
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(15)),
            Err(_) => break,
        }
    }
    #[cfg(unix)]
    {
        use rustix::process::{Pid, Signal, kill_process_group};
        let _ = kill_process_group(Pid::from_child(&child), Signal::KILL);
    }
    let _ = child.kill();
    let _ = child.wait();
    None
}

fn repository(origin: &str) -> Option<&str> {
    static REPO: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}$").unwrap()
    });
    let name = [
        "https://github.com/",
        concat!("git@", "github.com:"),
        concat!("ssh://git@", "github.com/"),
    ]
    .into_iter()
    .find_map(|prefix| origin.strip_prefix(prefix))?;
    let name = name.strip_suffix('/').unwrap_or(name);
    let name = name.strip_suffix(".git").unwrap_or(name);
    (REPO.is_match(name) && !name.ends_with("/.") && !name.ends_with("/..")).then_some(name)
}

fn ci_state(raw: &str) -> &'static str {
    let Ok(Value::Array(rows)) = serde_json::from_str(raw) else {
        return "unavailable";
    };
    if rows.is_empty() {
        return "no runs";
    }
    let mut failed = false;
    let mut running = false;
    let mut cancelled = false;
    let mut unknown = false;
    let mut passed = false;
    for row in rows {
        let (Some(status), Some(outcome)) = (row["status"].as_str(), row["conclusion"].as_str())
        else {
            return "unavailable";
        };
        running |= status != "completed";
        match outcome {
            "failure" | "timed_out" | "startup_failure" | "action_required" => failed = true,
            "cancelled" => cancelled = true,
            "success" => passed = true,
            "neutral" | "skipped" => (),
            _ => unknown = true,
        }
    }
    if failed {
        "failing"
    } else if running {
        "running"
    } else if cancelled {
        "cancelled"
    } else if unknown {
        "unavailable"
    } else if passed {
        "passing"
    } else {
        "skipped"
    }
}

const DEFINITIONS: &[&str] = &[
    "grep",
    "--cached",
    "--threads=1",
    "--no-color",
    "--no-textconv",
    "--no-recurse-submodules",
    "-h",
    "-c",
    "-I",
    "-E",
    concat!(
        r"^[[:space:]]*((async )?def test_|(it|test)(\.[a-z]+)?[[:space:]]*\(|",
        r"func Test[A-Z_]|#\[(tokio::)?test\])"
    ),
    "--",
    "*test*.py",
    "*.test.*",
    "*.spec.*",
    "*_test.go",
    "*.rs",
];

struct Estimate {
    root: PathBuf,
    sampled: Instant,
    count: String,
}

fn definitions(root: &Path, run: impl FnOnce() -> Option<String>) -> String {
    // One entry, for the lifetime of the interactive monitor thread.
    thread_local! {
        static LAST: RefCell<Option<Estimate>> = const { RefCell::new(None) };
    }
    LAST.with_borrow_mut(|last| {
        if let Some(prior) = last
            && prior.root == root
            && prior.sampled.elapsed() < Duration::from_secs(300)
        {
            return prior.count.clone();
        }
        let total = run().and_then(|s| {
            s.lines()
                .try_fold(0_u64, |n, line| n.checked_add(line.parse().ok()?))
        });
        let mut count = String::new();
        if let Some(n) = total.filter(|&n| n != 0) {
            count = n.to_string();
            for i in (1..count.len()).rev().skip(2).step_by(3) {
                count.insert(i, ',');
            }
        }
        *last = Some(Estimate {
            root: root.to_owned(),
            sampled: Instant::now(),
            count: count.clone(),
        });
        count
    })
}

fn inspect(
    folder: &Path,
    cancel: &AtomicBool,
    mut probe: impl FnMut(Tool, &[&str]) -> Option<String>,
) -> Value {
    let mut result = json!({"branch":"","ci":"","revision":"","tests":"","declarations":""});
    let Some(root) = folder.ancestors().find(|dir| dir.join(".git").exists()) else {
        return result;
    };
    let mut run = |tool, args: &[&str]| {
        if cancel.load(Ordering::Acquire) {
            None
        } else {
            probe(tool, args)
        }
    };
    let branch = run(Tool::Git, &["symbolic-ref", "--quiet", "HEAD"]);
    let sha = run(Tool::Git, &["rev-parse", "--verify", "HEAD"]).filter(|s| {
        matches!(s.len(), 40 | 64)
            && s.bytes()
                .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
    });
    if let Some(name) = branch {
        let name = name.strip_prefix("refs/heads/").unwrap_or(&name);
        if name.len() <= 1024
            && !name.chars().any(|c| {
                c.is_control() || matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
            })
        {
            result["branch"] = json!(name);
        }
    } else if let Some(head) = &sha {
        result["branch"] = json!(&head[..7]);
    }
    if root != folder || cancel.load(Ordering::Acquire) {
        return result;
    }
    let count = definitions(folder, || run(Tool::Git, DEFINITIONS));
    if !count.is_empty() {
        result["declarations"] = json!(count);
        result["tests"] = json!(format!("~{count} tests"));
    }
    if let Some(head) = sha.filter(|s| s.len() == 40)
        && let Some(remote) = run(
            Tool::Git,
            &[
                "config",
                "--local",
                "--no-includes",
                "--get",
                "remote.origin.url",
            ],
        )
        && let Some(name) = repository(&remote)
    {
        let runs = run(
            Tool::Gh,
            &[
                "run",
                "list",
                "--repo",
                &format!("github.com/{name}"),
                "--commit",
                &head,
                "--limit",
                "100",
                "--json",
                "status,conclusion",
            ],
        );
        if !cancel.load(Ordering::Acquire) {
            result["revision"] = json!(&head[..8]);
            result["ci"] = json!(ci_state(runs.as_deref().unwrap_or_default()));
        }
    }
    result
}

/// Call only on the monitor thread after confirming trust and the project-line setting.
pub fn report(folder: &Path, cancel: &AtomicBool) -> Value {
    let Ok(folder) = folder.canonicalize() else {
        return json!({});
    };
    inspect(&folder, cancel, |tool, args| {
        collect(
            command(tool, &folder)?.args(args),
            cancel,
            Duration::from_secs(8),
        )
    })
}

/// Extract only counts from completed test summaries. Never echo command text.
pub fn test_summary(output: &str) -> Option<String> {
    static ANSI: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])").unwrap()
    });
    static PYTEST: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^=*\s*([0-9]+ \w+(?:, [0-9]+ \w+)*) in [0-9.]+s(?: \([0-9:]+\))?\s*=*$")
            .unwrap()
    });
    static CARGO: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^test result: (?:ok|FAILED)\. ([0-9]{1,9}) passed; ([0-9]{1,9}) failed;")
            .unwrap()
    });
    static BUN: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?m)^\s*([0-9]{1,9}) pass\s+(?:([0-9]{1,9}) skip\s+)?([0-9]{1,9}) fail\s*$")
            .unwrap()
    });
    let plain = ANSI.replace_all(output, "");
    for line in plain.lines().rev() {
        if let Some(m) = PYTEST.captures(line.trim()) {
            let counts = [
                "passed", "failed", "error", "errors", "skipped", "xfailed", "xpassed",
            ]
            .into_iter()
            .filter_map(|name| {
                m[1].rsplit(", ").find(|item| {
                    item.split_once(' ')
                        .is_some_and(|(n, label)| label == name && n.len() <= 9)
                })
            })
            .collect::<Vec<_>>()
            .join(", ");
            return (!counts.is_empty()).then_some(counts);
        }
        if let Some(m) = CARGO.captures(line) {
            return Some(format!("{} passed, {} failed", &m[1], &m[2]));
        }
    }
    let m = BUN.captures(&plain)?;
    let mut text = format!("{} passed, {} failed", &m[1], &m[3]);
    if let Some(n) = m.get(2) {
        text.push_str(&format!(", {} skipped", n.as_str()));
    }
    Some(text)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn completed_summaries_only_include_counts() {
        for (output, expected) in [
            (
                "exit 1\n=== 1 failed, 12 passed, 2 skipped in 2.4s ===",
                "12 passed, 1 failed, 2 skipped",
            ),
            ("exit 0\n\x1b[32m4 passed\x1b[0m in 0.12s\r\n", "4 passed"),
            (
                "1 xpassed, 3 errors, 2 warnings, 9 xfailed in 63.3s (0:01:03)",
                "3 errors, 9 xfailed, 1 xpassed",
            ),
            (
                "exit 0\n 12 pass\n 0 fail\nRan 12 tests",
                "12 passed, 0 failed",
            ),
            (" 1 pass\n 2 skip\n 3 fail", "1 passed, 3 failed, 2 skipped"),
            (
                "test result: ok. 2 passed; 0 failed;\ntest result: FAILED. 3 passed; 1 failed; ignored",
                "3 passed, 1 failed",
            ),
        ] {
            assert_eq!(test_summary(output).as_deref(), Some(expected));
        }
        for output in [
            "Expect 4 passed but got none",
            "1 passed",
            "2 warnings in 0.10s",
            "1 pass\n",
            "1 failed in 1s, more",
        ] {
            assert_eq!(test_summary(output), None);
        }
    }

    #[test]
    fn run_state_requires_complete_well_formed_results() {
        for (runs, expected) in [
            (vec![], "no runs"),
            (
                vec![("completed", "success"), ("completed", "neutral")],
                "passing",
            ),
            (vec![("completed", "skipped")], "skipped"),
            (vec![("completed", "cancelled")], "cancelled"),
            (vec![("completed", "success"), ("queued", "")], "running"),
            (vec![("queued", ""), ("completed", "timed_out")], "failing"),
            (
                vec![("completed", "success"), ("completed", "unknown")],
                "unavailable",
            ),
        ] {
            let rows: Vec<_> = runs
                .into_iter()
                .map(|(status, conclusion)| json!({"status":status,"conclusion":conclusion}))
                .collect();
            assert_eq!(ci_state(&json!(rows).to_string()), expected);
        }
        for data in [
            "",
            "{}",
            r#"[{"conclusion":"success"}]"#,
            r#"[{"status":"completed","conclusion":null}]"#,
        ] {
            assert_eq!(ci_state(data), "unavailable");
        }
    }

    #[test]
    fn queries_only_exact_commit_on_github_and_caches_index() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir(dir.path().join(".git")).unwrap();
        let mut scans = 0;
        for prefix in [
            "https://github.com/",
            concat!("git@", "github.com:"),
            concat!("ssh://git@", "github.com/"),
        ] {
            let head = "a".repeat(40);
            let data = inspect(dir.path(), &AtomicBool::new(false), |tool, args| {
                match (tool, args[0]) {
                    (Tool::Git, "symbolic-ref") => Some("refs/heads/topic/a".into()),
                    (Tool::Git, "rev-parse") => Some(head.clone()),
                    (Tool::Git, "config") => {
                        assert_eq!(
                            args,
                            [
                                "config",
                                "--local",
                                "--no-includes",
                                "--get",
                                "remote.origin.url"
                            ]
                        );
                        Some(format!("{prefix}sample/repo.git/"))
                    }
                    (Tool::Git, "grep") => {
                        scans += 1;
                        Some("20\n1234547".into())
                    }
                    (Tool::Gh, _) => {
                        assert_eq!(
                            args,
                            [
                                "run",
                                "list",
                                "--repo",
                                "github.com/sample/repo",
                                "--commit",
                                &head,
                                "--limit",
                                "100",
                                "--json",
                                "status,conclusion"
                            ]
                        );
                        Some("[]".into())
                    }
                    _ => unreachable!(),
                }
            });
            assert_eq!(
                data,
                json!({"branch":"topic/a","ci":"no runs","revision":"aaaaaaaa","tests":"~1,234,567 tests","declarations":"1,234,567"})
            );
        }
        assert_eq!(scans, 1);
    }

    #[test]
    fn no_lookup_after_cancellation_invalid_origin_or_invalid_head() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir(dir.path().join(".git")).unwrap();
        for remote in [
            "https://github.com.evil.org/x/y",
            concat!("git@", "github.com:a/b;echo"),
            concat!("ssh://other@", "github.com/a/b"),
            concat!("git@", "github.com:a/.."),
            "file:///a/b",
            "https://github.com/a/b",
            "",
        ] {
            let cancel = AtomicBool::new(false);
            let result = inspect(dir.path(), &cancel, |tool, args| {
                assert_eq!(tool, Tool::Git);
                match args[0] {
                    "rev-parse" if remote.is_empty() => Some("bad".into()),
                    "rev-parse" => Some("b".repeat(40)),
                    "config" => {
                        if remote == "https://github.com/a/b" {
                            cancel.store(true, Ordering::Release);
                        }
                        Some(remote.into())
                    }
                    _ => None,
                }
            });
            assert_eq!(result["ci"], "");
            assert_eq!(
                result["branch"],
                if remote.is_empty() { "" } else { "bbbbbbb" }
            );
        }
        inspect(dir.path(), &AtomicBool::new(true), |_, _| {
            panic!("probe after stop")
        });
    }

    #[test]
    fn nested_folder_shows_branch_only() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join(".git"), "gitdir: ../worktree").unwrap();
        let data = inspect(
            &dir.path().join("nested"),
            &AtomicBool::new(false),
            |tool, args| {
                assert_eq!(tool, Tool::Git);
                match args[0] {
                    "symbolic-ref" => Some("refs/heads/topic".into()),
                    "rev-parse" => Some("a".repeat(40)),
                    _ => panic!("unexpected project lookup"),
                }
            },
        );
        assert_eq!(data["branch"], "topic");
        assert_eq!(data["tests"], "");
        assert_eq!(data["ci"], "");
    }

    #[cfg(unix)]
    #[test]
    fn counts_only_indexed_tests_in_an_isolated_repository() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let cancel = AtomicBool::new(false);
        let git = |args: &[&str]| {
            let mut cmd = command(Tool::Git, &root).unwrap();
            assert!(Path::new(cmd.get_program()).is_absolute());
            assert!(!Path::new(cmd.get_program()).starts_with(&root));
            assert!(
                cmd.get_envs()
                    .all(|(key, _)| !key.to_string_lossy().contains("TOKEN"))
            );
            collect(cmd.args(args), &cancel, Duration::from_secs(8)).expect("git fixture")
        };
        git(&["init", "-q", "--initial-branch=sample"]);
        for (name, text) in [
            (
                "test_example.py",
                "def test_ok():\n    raise Exception()\nasync def test_other(): pass",
            ),
            ("example.spec.ts", " test.skip('ok', () => {})"),
            ("example_test.go", "func TestOther() {}"),
            ("lib.rs", " #[tokio::test]\nasync fn check() {}"),
        ] {
            std::fs::write(root.join(name), text).unwrap();
            git(&["add", "--", name]);
        }
        std::fs::write(root.join("lib.rs"), "").unwrap();
        std::fs::write(root.join("test_untracked.py"), "def test_missing(): pass").unwrap();
        let data = report(&root, &cancel);
        assert_eq!(data["branch"], "sample");
        assert_eq!(data["ci"], "");
        assert_eq!(data["declarations"], "5");
        assert_eq!(data["tests"], "~5 tests");
    }

    #[cfg(unix)]
    #[test]
    fn timeout_and_cancel_discard_process_output() {
        use std::os::unix::process::CommandExt;
        let dir = tempfile::tempdir().unwrap();
        for timeout in [true, false] {
            let mut cmd = Command::new("/bin/sh");
            cmd.current_dir(dir.path())
                .env_clear()
                .process_group(0)
                .args(["-c", "printf partial; exec /bin/sleep 5"]);
            let cancel = AtomicBool::new(false);
            std::thread::scope(|scope| {
                if !timeout {
                    scope.spawn(|| {
                        std::thread::sleep(Duration::from_millis(50));
                        cancel.store(true, Ordering::Release);
                    });
                }
                let duration = if timeout {
                    Duration::from_millis(50)
                } else {
                    Duration::from_secs(8)
                };
                assert!(collect(&mut cmd, &cancel, duration).is_none());
            });
        }
    }
}
