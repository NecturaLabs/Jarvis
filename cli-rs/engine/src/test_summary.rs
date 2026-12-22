//! What a test run reported.
use regex::Regex;
use std::sync::LazyLock;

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
}
