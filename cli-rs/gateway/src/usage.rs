use jarvis_contracts::words;
use jiff::{Timestamp, ZonedDateTime};
use serde_json::Value;

pub(crate) fn reset_time(seconds: f64, clock_24h: bool) -> Option<String> {
    if seconds <= 0.0 {
        return None;
    }
    let today = ZonedDateTime::now();
    let local = Timestamp::from_second(seconds as i64)
        .ok()?
        .to_zoned_datetime(today.time_zone().clone());
    let days = local.date().duration_since(today.date()).as_secs() / 86400;
    Some(words::reset(
        days,
        &local.strftime("%a").to_string(),
        &local.strftime("%Y-%m-%d").to_string(),
        &words::clock(local.hour(), local.minute(), clock_24h),
    ))
}

/// Render token and transfer windows without changing the raw usage data.
pub fn format_usage_lines(data: &Value, clock_24h: bool) -> Vec<String> {
    let tier = data["tier"].as_str().unwrap_or("T1");
    let suffix = if data["paused"] == true {
        " (paused)"
    } else {
        ""
    };
    let mut lines = vec![format!("Tier: {tier}{suffix}")];
    for (key, label, transfer) in [
        ("five_hours", "5-hour", false),
        ("week", "Weekly", false),
        ("upload", "Uploads/h", true),
        ("download", "Downloads/h", true),
    ] {
        if transfer && data.get(key).is_none() {
            continue;
        }
        let raw = &data[key];
        let Some(used) = raw["used"].as_u64() else {
            lines.push(format!("{label:<11} unavailable"));
            continue;
        };
        let amount = if transfer {
            words::bytes
        } else {
            words::tokens
        };
        let shown = amount(used);
        let Some(limit) = raw["limit"].as_u64().filter(|n| *n > 0) else {
            lines.push(format!("{label:<11} {shown}  (unlimited)"));
            continue;
        };
        let fraction = (used as f64 / limit as f64).min(1.0);
        let filled = (16.0 * fraction).round_ties_even() as usize;
        let bar = format!("{}{}", "#".repeat(filled), ".".repeat(16 - filled));
        let percent = (100.0 * fraction).round_ties_even() as usize;
        let limit = amount(limit);
        let reset = raw["resets"]
            .as_f64()
            .or_else(|| raw["resets_at"].as_f64())
            .and_then(|n| reset_time(n, clock_24h))
            .map(|s| format!(" (resets {s})"))
            .unwrap_or_default();
        lines.push(format!(
            "{label:<11} [{bar}] {percent:3}%  {shown} / {limit}{reset}"
        ));
    }
    lines
}
