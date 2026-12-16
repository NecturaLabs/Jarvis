use crate::{
    field,
    history::clock,
    menu::hints,
    text::{Ink, Row, cells, clean, fit},
};
use serde_json::Value;

pub(crate) const MODES: [(&str, &str, &str); 6] = [
    ("ask", "Ask", "Asks before edits and most commands"),
    (
        "auto_edit",
        "Auto-accept edits",
        "Edits files, asks before most commands",
    ),
    ("plan", "Plan", "Proposes steps, no edits or commands"),
    ("yolo", "YOLO", "No local prompts, skips repeats"),
    ("yolofr", "YOLOFR", "No local prompts, allows repeats"),
    ("read_only", "Read-only", "Read files only"),
];

pub(crate) fn mode(data: &Value) -> usize {
    let name = field(data, "mode").to_ascii_lowercase().replace('-', "_");
    MODES.iter().position(|(m, ..)| *m == name).unwrap_or(5)
}

pub(crate) fn banner(data: &Value, w: usize) -> Vec<Row> {
    let build = &data["build"];
    let version = field(data, "version");
    let current = if build.is_null() || build == 0 || build == "" || build == "0" {
        if version.is_empty() {
            "development".into()
        } else {
            version.into()
        }
    } else {
        format!(
            "b{}",
            build
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| build.to_string())
                .trim_start_matches('b')
        )
    };
    let target = field(data, "update_target");
    let mut version = if build == "dev" && target.is_empty() {
        "development".into()
    } else if !target.is_empty() {
        format!("restart to update ({current} > {target})")
    } else if !field(data, "date").is_empty() {
        format!("{current} ({})", field(data, "date"))
    } else {
        current
    };
    if let Some(notice) = data["update"].as_str() {
        version.push_str(&format!("  {notice}"));
    }
    let effort = field(data, "effort");
    let mut chars = effort.chars();
    let effort = chars.next().map_or(String::new(), |c| {
        c.to_uppercase().collect::<String>() + chars.as_str()
    });
    let model = format!("{} ({effort} Effort)", field(data, "model"));
    let show = data["plain"] != true && w >= 38 && (target.is_empty() || cells(&version) + 18 <= w);
    let folder = std::path::Path::new(field(data, "folder"));
    let display = std::env::home_dir()
        .and_then(|home| {
            folder
                .strip_prefix(home)
                .ok()
                .map(|rel| std::path::Path::new("~").join(rel))
        })
        .unwrap_or_else(|| folder.to_path_buf());
    // Keep the project visible before spending columns on the label or its parents.
    let folder_logo = "  ▀█▀█▀  ";
    let room = w.saturating_sub(if show { cells(folder_logo) } else { 0 });
    let mut directory = display.to_string_lossy();
    let mut label = "Working Directory: ";
    if cells(label) + cells(&directory) > room {
        label = "Folder: ";
        if cells(label) + cells(&directory) > room
            && display.components().count() > 1
            && let Some(name) = display.file_name()
        {
            directory = format!("…{}{}", std::path::MAIN_SEPARATOR, name.to_string_lossy()).into();
        }
    }
    let mut rows = vec![];
    for (logo, key, value) in [
        ("  ▄███▄  ", "Version: ", version.as_str()),
        (" ▐█ ▄ █▌ ", "Model: ", model.as_str()),
        (folder_logo, label, directory.as_ref()),
    ] {
        let mut row = Row::new(if show { logo } else { "" }, Ink::Cyan);
        row.push(&fit(key, w.saturating_sub(row.width)), Ink::Plain);
        row.push(
            &fit(value, w.saturating_sub(row.width)),
            if !target.is_empty() && key == "Version: " {
                Ink::Warn
            } else {
                Ink::Muted
            },
        );
        rows.push(row);
    }
    rows
}

pub(crate) fn title_rule(title: &str, w: usize) -> Row {
    let title = fit(title, w.saturating_sub(12).min(40));
    if title.is_empty() {
        return Row::new(&"─".repeat(w), Ink::Rule);
    }
    let mut row = Row::new(&"─".repeat(w - cells(&title) - 4), Ink::Rule);
    row.push(&format!(" {title} "), Ink::Pink);
    row.push("──", Ink::Rule);
    row
}

fn tone(pct: f64) -> Ink {
    if pct >= 100. {
        Ink::Error
    } else if pct >= 80. {
        Ink::Warn
    } else {
        Ink::Muted
    }
}

fn metrics(data: &Value, space: usize) -> Row {
    let mut parts = Vec::new();
    let mut room = space;
    for (key, label) in [
        ("context_pct", "CTX"),
        ("cpu", "CPU"),
        ("ram", "RAM"),
        ("gpu", "GPU"),
        ("vram", "VRAM"),
    ] {
        let metric = if key == "context_pct" {
            &data[key]
        } else {
            &data["resources"][key]
        };
        let Some(pct) = metric.as_f64().or_else(|| metric["percent"].as_f64()) else {
            continue;
        };
        if !(0.0..=100.).contains(&pct) {
            continue;
        }
        let label = if key != "context_pct" && data["resources"]["scope"] == "WSL" {
            format!("WSL {label}")
        } else {
            label.to_owned()
        };
        let compact = format!("{pct:.0}%");
        let size = label.len() + 1 + compact.len() + usize::from(!parts.is_empty());
        if size > room {
            break;
        }
        room -= size;
        let full = match (metric["used_gb"].as_f64(), metric["total_gb"].as_f64()) {
            (Some(used), Some(total)) if total > 0. && (0.0..=total).contains(&used) => {
                let used = if used.fract() != 0. {
                    format!("{used:.1}")
                } else {
                    format!("{used:.0}")
                };
                Some(format!("{used}/{total:.0} GB ({compact})"))
            }
            _ => None,
        };
        parts.push((label, compact, full, tone(pct)));
    }
    let mut row = Row::default();
    for (label, compact, full, color) in parts {
        if row.width > 0 {
            row.push(" ", Ink::Plain);
        }
        row.push(&label, Ink::Plain);
        row.push(" ", Ink::Plain);
        if let Some(full) = full
            && full.len() <= room + compact.len()
        {
            room -= full.len() - compact.len();
            row.push(&full, color);
        } else {
            row.push(&compact, color);
        }
    }
    row
}

pub(crate) fn footer(data: &Value, w: usize, exit: bool, busy: Option<&str>) -> Row {
    let mut row = Row::default();
    let mut end = Row::default();
    if let Some(detail) = busy {
        let label = if w >= 26 { "ESC to interrupt" } else { "ESC" };
        let mic = if data["ptt_recording"] == true {
            "REC · "
        } else if !matches!(field(data, "voice"), "" | "off" | "disabled" | "false") {
            "MIC · "
        } else {
            ""
        };
        row = hints(&format!("{mic}{label}"), w);
        end = metrics(data, w.saturating_sub(row.width + 2).min(8));
        let room = w.saturating_sub(row.width + end.width + 3);
        if !detail.is_empty() && room > 0 {
            row.push("  ", Ink::Plain);
            row.spans.extend(hints(detail, room).spans);
            row.width = cells(&row.text());
        }
    } else {
        let index = mode(data);
        let (_, label, description) = MODES[index];
        let voice = field(data, "voice");
        let recording = data["ptt_recording"] == true;
        let mic = recording || !matches!(voice, "" | "off" | "disabled" | "false");
        let compact = w < 42;
        if mic {
            let tag = match (recording, compact) {
                (true, true) => "REC".into(),
                (true, false) => format!("● REC ({} stop)", crate::input::ptt_key(data).label),
                (false, true) => "MIC".into(),
                (false, false) => format!("● MIC:{voice}"),
            };
            row.push(&fit(&format!("{tag} · "), w), Ink::Error);
        }
        if exit {
            let msg = if compact {
                "CTRL+C exit · "
            } else {
                "Press CTRL+C again to exit · "
            };
            row.push(&fit(msg, w.saturating_sub(row.width)), Ink::Warn);
        }
        let color = match index {
            1 => Ink::Warn,
            2 => Ink::Good,
            3 | 4 => Ink::Error,
            _ => Ink::Cyan,
        };
        let label = if compact && index == 1 { "Auto" } else { label };
        row.push(&fit(label, w.saturating_sub(row.width)), color);
        if data["shell_allowed"] == true && !matches!(index, 3 | 4) {
            row.push(
                &fit(" · Shell allowed", w.saturating_sub(row.width)),
                Ink::Warn,
            );
        }
        let hint = if w < 56 || index == 5 {
            ""
        } else if w < 88 {
            " (SHIFT+TAB)"
        } else {
            " (SHIFT+TAB to cycle)"
        };
        let spare = w.saturating_sub(row.width + hint.len() + 2);
        if spare > 0 {
            end = metrics(data, spare);
            if !field(data, "ci").is_empty() {
                let ci = format!("CI {}  ", field(data, "ci"));
                if cells(&ci) + end.width <= spare {
                    let mut next = Row::new(
                        &ci,
                        match field(data, "ci") {
                            "failing" => Ink::Error,
                            "passing" => Ink::Good,
                            _ => Ink::Warn,
                        },
                    );
                    next.width += end.width;
                    next.spans.extend(end.spans);
                    end = next;
                }
            }
            if !field(data, "tests").is_empty() {
                let label = field(data, "tests");
                let tests = if label.starts_with('~') {
                    format!("{label}  ")
                } else {
                    format!("Local {label}  ")
                };
                if cells(&tests) + end.width <= spare {
                    let mut next = Row::new(&tests, Ink::Muted);
                    next.width += end.width;
                    next.spans.extend(end.spans);
                    end = next;
                }
            }
            if spare >= end.width + cells(description) + 3 {
                row.push(&format!(" · {description}"), Ink::Muted);
            }
            row.push(hint, Ink::Plain);
            let branch = field(data, "branch");
            if !branch.is_empty() && field(data, "title").is_empty() {
                let text = format!(" · {} ({})", field(data, "folder"), fit(branch, 20));
                if row.width + end.width + cells(&text) + 2 <= w {
                    row.push(&text, Ink::Muted);
                }
            }
        }
    }
    if end.width > 0 {
        row.push(
            &" ".repeat(w.saturating_sub(row.width + end.width)),
            Ink::Plain,
        );
        row.width += end.width;
        row.spans.extend(end.spans);
    }
    row
}

fn amount(n: u64, bytes: bool) -> String {
    let x = n as f64;
    if bytes {
        if n >= 1048576 {
            format!("{:.1} MiB", x / 1048576.)
        } else if n >= 1024 {
            format!("{:.1} KiB", x / 1024.)
        } else {
            format!("{n} B")
        }
    } else if n >= 1_000_000 {
        format!("{:.2}M", x / 1e6)
    } else if n >= 1_000 {
        format!("{:.1}k", x / 1e3)
    } else {
        n.to_string()
    }
}

pub(crate) fn panel(data: &Value, tab: usize, w: usize) -> Vec<Row> {
    let mut rows = vec![];
    let mut add = |s: &str, ink| rows.extend(Row::new(&clean(s), ink).wrap(w, "  ", ink));
    if let Some(display) = data[if tab == 0 {
        "status_text"
    } else {
        "usage_text"
    }]
    .as_str()
    {
        add(display, Ink::Plain);
    } else if tab == 0 {
        for (label, key) in [
            ("Jarvis", "version"),
            ("Gateway", "gateway"),
            ("Session", "session_id"),
            ("Name", "title"),
            ("Project", "folder"),
            ("Branch", "branch"),
            ("Model", "model"),
            ("Effort", "effort"),
            ("Permissions", "mode"),
            ("Voice", "voice"),
            ("Time format", "time_format"),
            ("CI", "ci"),
            ("Revision", "revision"),
            ("Test declarations", "declarations"),
            ("Tests", "tests"),
            ("Media", "media_dir"),
            ("Config", "config_file"),
            ("Audit", "audit_file"),
        ] {
            if !field(data, key).is_empty() {
                add(&format!("{label}   {}", field(data, key)), Ink::Plain);
            }
        }
        let readings = metrics(data, 256);
        if readings.width > 0 {
            rows.extend(readings.wrap(w, "  ", Ink::Plain));
        }
    } else if let Some(usage) = data["usage"].as_object() {
        let tier = usage
            .get("tier")
            .and_then(Value::as_str)
            .unwrap_or_default();
        add(&format!("Token usage ({tier})"), Ink::Active);
        if usage.get("paused") == Some(&Value::Bool(true)) {
            add("Paused", Ink::Warn);
        }
        for (key, title, bytes) in [
            ("five_hours", "Five hours", false),
            ("week", "Weekly", false),
            ("upload", "Uploads", true),
            ("download", "Downloads", true),
        ] {
            let value = &data["usage"][key];
            if bytes && value.is_null() {
                continue;
            }
            if key == "upload" {
                add("Hourly transfers", Ink::Active);
            }
            let Some(used) = value["used"].as_u64() else {
                add(&format!("{title}  Unavailable"), Ink::Muted);
                continue;
            };
            let limit = value["limit"].as_u64().unwrap_or(0);
            let amount = if limit == 0 {
                amount(used, bytes)
            } else {
                format!("{} / {}", amount(used, bytes), amount(limit, bytes))
            };
            let pct = 100. * used as f64 / limit.max(1) as f64;
            add(
                &format!("{title}   {amount}{}", if bytes { "" } else { " tokens" }),
                if limit == 0 { Ink::Plain } else { tone(pct) },
            );
            if limit == 0 {
                add("Unlimited", Ink::Muted);
                continue;
            }
            let size = if data["plain"] == true {
                0
            } else {
                w.saturating_sub(15).min(40)
            };
            let filled = ((pct.min(100.) * size as f64 / 100.).round() as usize)
                .max(usize::from(used > 0))
                .min(size);
            let label = if pct > 0. && pct < 1. {
                "<1%".into()
            } else {
                format!("{pct:.0}%")
            };
            add(
                &format!(
                    "{}{} {label} used",
                    "█".repeat(filled),
                    "░".repeat(size - filled)
                ),
                tone(pct),
            );
            if let Some(epoch) = value["resets_at"]
                .as_i64()
                .or_else(|| value["resets"].as_i64())
                && epoch > 0
                && let Ok(ts) = jiff::Timestamp::from_second(epoch)
            {
                let local = ts.to_zoned(jiff::tz::TimeZone::system());
                add(
                    &format!(
                        "Resets {} {}",
                        local.date(),
                        clock(local.hour(), local.minute(), field(data, "time_format"))
                    ),
                    Ink::Muted,
                );
            }
        }
    } else {
        add("Loading usage…", Ink::Muted);
    }
    rows
}
