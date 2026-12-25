//! Commands for PowerShell on Windows. Elsewhere `cmd.exe` runs them, which knows no cmdlet.
use regex::Regex;
use std::sync::LazyLock;

/// A cmdlet or an alias of its kind where a command can begin, or something only PowerShell reads.
static SPEECH: LazyLock<Option<Regex>> = LazyLock::new(|| {
    let verbs = "add|clear|compare|convert|convertfrom|convertto|copy|expand|compress|export|find|foreach|format|get|group|import|install|invoke|join|measure|move|new|out|read|remove|rename|resolve|restart|resume|save|select|set|sort|split|start|stop|tee|test|update|wait|where|write";
    Regex::new(&format!(
        r"(?i)(?:^|[|;&({{=\n])\s*(?:{verbs})-[a-z]+\b|\$env:|(?:^|[;\n{{(])\s*\$\w+(?:\.\w+)*\s*[-+]?=|\[(?:system\.)?(?:io|math|environment|convert|datetime|text|net)[.\w]*\]::"
    ))
    .ok()
});

/// What stands in no quotes, so a pattern to search for is not taken for a command.
fn unquoted(script: &str) -> String {
    let mut quote = None;
    let mut out = String::new();
    for ch in script.chars() {
        match quote {
            Some(open) if ch == open => quote = None,
            Some(_) => {}
            None if matches!(ch, '"' | '\'') => {
                quote = Some(ch);
                out.push('_');
            }
            None => out.push(ch),
        }
    }
    out
}

/// Whether a command is meant for PowerShell. One that names its shell itself is left to it.
#[cfg_attr(not(windows), allow(dead_code))]
pub(crate) fn speaks(script: &str) -> bool {
    let bare = unquoted(script);
    let first = bare.split_whitespace().next().unwrap_or_default();
    let first = first.rsplit(['\\', '/']).next().unwrap_or_default();
    let first = first.to_ascii_lowercase();
    let named = matches!(
        first.trim_end_matches(".exe"),
        "cmd" | "powershell" | "pwsh" | "bash" | "wsl" | "sh"
    );
    !named && SPEECH.as_ref().is_some_and(|speech| speech.is_match(&bare))
}

/// Windows PowerShell knows no `&&`.
#[cfg_attr(not(windows), allow(dead_code))]
fn spelled(script: &str) -> String {
    let mut quote = None;
    let mut out = String::new();
    let mut rest = script.chars().peekable();
    while let Some(ch) = rest.next() {
        match quote {
            Some(open) if ch == open => quote = None,
            Some(_) => {}
            None if matches!(ch, '"' | '\'') => quote = Some(ch),
            None if ch == '&' && rest.peek() == Some(&'&') => {
                rest.next();
                out.push_str("; if (-not $?) { exit 1 };");
                continue;
            }
            None => {}
        }
        out.push(ch);
    }
    out
}

#[cfg(windows)]
pub(crate) fn command(script: &str) -> std::io::Result<std::process::Command> {
    let newer = std::env::var_os("PATH").and_then(|path| {
        std::env::split_paths(&path)
            .map(|folder| folder.join("pwsh.exe"))
            .find(|program| program.is_absolute() && program.is_file())
    });
    let program = match newer {
        Some(program) => program,
        None => crate::process::system_tool("WindowsPowerShell")?
            .join("v1.0")
            .join("powershell.exe"),
    };
    let mut command = std::process::Command::new(program);
    command.args([
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
    ]);
    // Letters outside English would be lost, and the exit code of a program would become 1.
    command.arg(format!(
        "$ProgressPreference = 'SilentlyContinue'; [Console]::OutputEncoding = [Text.UTF8Encoding]::new(); {}\nif (-not $?) {{ if ($LASTEXITCODE) {{ exit $LASTEXITCODE }}; exit 1 }}",
        spelled(script)
    ));
    Ok(command)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn powershell_is_known_by_its_commands() {
        for script in [
            "Get-Content x.log -Tail 15",
            "get-childitem -Recurse | Select-Object -First 5",
            "dir | Where-Object { $_.Length -gt 5 }",
            "$env:PATH",
            "$files = dir; $files.Count",
            "cd src && Get-ChildItem",
            "[System.IO.File]::ReadAllText('a')",
        ] {
            assert!(speaks(script), "{script}");
        }
        for script in [
            "type x.log",
            "npm run build && npm test",
            "powershell -Command \"Get-Content x.log\"",
            "cmd /c \"x.exe x > x.txt 2>&1 & echo DONE >> x.txt\"",
            "rg \"Get-Content\" src",
            "git log --format=%s",
            "docker compose up test-runner",
            "echo %PATH%",
            "npx create-vite",
        ] {
            assert!(!speaks(script), "{script}");
        }
    }

    #[test]
    fn a_sequence_is_spelled_for_the_older_powershell_too() {
        assert_eq!(
            spelled("cd a && Get-Date -Format \"a && b\""),
            "cd a ; if (-not $?) { exit 1 }; Get-Date -Format \"a && b\""
        );
    }
}
