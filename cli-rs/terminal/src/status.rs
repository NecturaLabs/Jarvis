use crate::{
    field,
    history::clock,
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

pub(crate) fn title_rule(title: &str, w: usize, ink: Ink) -> Row {
    let title = fit(title, w.saturating_sub(12).min(40));
    if title.is_empty() {
        return Row::new(&"─".repeat(w), ink);
    }
    let mut row = Row::new(&"─".repeat(w - cells(&title) - 4), ink);
    row.push(&format!(" {title} "), Ink::Pink);
    row.push("──", ink);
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

struct Reading {
    label: String,
    percent: String,
    full: Option<String>,
    ink: Ink,
}

fn readings(data: &Value) -> Vec<Reading> {
    let mut readings = vec![];
    for (key, label) in [
        ("context_pct", "CTX"),
        ("cpu", "CPU"),
        ("ram", "RAM"),
        ("gpu", "GPU"),
        ("vram", "VRAM"),
    ] {
        let context = key == "context_pct";
        let metric = if context {
            &data[key]
        } else {
            &data["resources"][key]
        };
        let Some(pct) = metric.as_f64().or_else(|| metric["percent"].as_f64()) else {
            continue;
        };
        if pct < 0.0 || (!context && pct > 100.) {
            continue;
        }
        let label = if !context && data["resources"]["scope"] == "WSL" {
            format!("WSL {label}")
        } else {
            label.to_owned()
        };
        let percent = format!("{pct:.0}%");
        let full = match (metric["used_gb"].as_f64(), metric["total_gb"].as_f64()) {
            (Some(used), Some(total)) if total > 0. && (0.0..=total).contains(&used) => {
                let used = if used.fract() != 0. {
                    format!("{used:.1}")
                } else {
                    format!("{used:.0}")
                };
                Some(crate::figures(
                    &format!("{used}/{total:.0} GB ({percent})"),
                    field(data, "number_format"),
                ))
            }
            _ => None,
        };
        readings.push(Reading {
            label,
            percent,
            full,
            ink: tone(pct.round_ties_even()),
        });
    }
    readings
}

fn single_line(text: &str) -> String {
    clean(text).replace(['\n', '\t'], " ")
}

// Spend only spare cells on detail. Never truncate a key chord or a reading.
fn take(room: &mut usize, width: usize) -> bool {
    if width > *room {
        return false;
    }
    *room -= width;
    true
}

fn control(row: &mut Row, key: &str, explanation: &str) {
    row.push(key, Ink::Plain);
    row.push(explanation, Ink::Muted);
}

fn project(row: &mut Row, data: &Value, room: &mut usize) {
    let ci = field(data, "ci");
    let tests = field(data, "tests");
    let branch = field(data, "branch");
    let mut extra = |item: String, ink| {
        let item = single_line(&item);
        if take(room, cells(&item) + 3) {
            row.push(" · ", Ink::Muted);
            row.push(&item, ink);
        }
    };
    if !ci.is_empty() {
        extra(
            format!("CI {ci}"),
            match ci {
                "passing" => Ink::Good,
                "failing" => Ink::Danger,
                "running" => Ink::Warn,
                _ => Ink::Muted,
            },
        );
    }
    if !tests.is_empty() {
        extra(
            if tests.starts_with('~') {
                tests.into()
            } else {
                format!("Local {tests}")
            },
            Ink::Muted,
        );
    }
    if !branch.is_empty() && field(data, "title").is_empty() {
        extra(
            format!("{} ({})", field(data, "folder"), fit(branch, 20)),
            Ink::Muted,
        );
    }
}

// The first action applies to the current draft. The alternatives are optional.
fn follow_controls(detail: &str, room: &mut usize, first: bool) -> Row {
    let mut row = Row::default();
    for (i, part) in detail.split(" · ").enumerate() {
        if (i == 0) != first {
            continue;
        }
        let Some((key, action)) = part.split_once(' ') else {
            break;
        };
        let pad = if first { "  " } else { " · " };
        if !matches!(key, "ENTER" | "CTRL+ENTER" | "CTRL+Q" | "CTRL+S")
            || !take(room, cells(pad) + cells(part))
        {
            break;
        }
        row.push(pad, Ink::Muted);
        control(&mut row, key, &format!(" {action}"));
    }
    row
}

fn append(row: &mut Row, other: Row) {
    row.width += other.width;
    row.spans.extend(other.spans);
}

impl Reading {
    fn width(&self) -> usize {
        cells(&self.label) + 2 + cells(&self.percent)
    }
}

fn append_meters(row: &mut Row, meters: &[Reading], mut room: usize) {
    let double = take(&mut room, meters.len().saturating_sub(1));
    let mut pad = room + 1;
    for m in meters {
        row.push(&" ".repeat(pad), Ink::Plain);
        row.push(&m.label, Ink::Plain);
        row.push(" ", Ink::Plain);
        row.push(&m.percent, m.ink);
        pad = 1 + usize::from(double);
    }
}

#[cfg(test)]
pub(crate) fn footer(data: &Value, w: usize, exit: bool, busy: Option<&str>) -> Row {
    prompt_footer(data, w, exit, busy, false)
}

/// The footer, which names shell mode in place of the permission mode while it is on.
pub(crate) fn prompt_footer(
    data: &Value,
    w: usize,
    exit: bool,
    busy: Option<&str>,
    shell_mode: bool,
) -> Row {
    let index = mode(data);
    let (_, name, _) = MODES[index];
    let name = if shell_mode { "! for shell mode" } else { name };
    let mode_ink = match index {
        _ if shell_mode => Ink::Pink,
        1 => Ink::Warn,
        2 => Ink::Good,
        3 | 4 => Ink::Danger,
        _ => Ink::Muted,
    };
    let recording = data["ptt_recording"] == true;
    let voice = field(data, "voice");
    let mic = recording || !matches!(voice, "" | "off" | "disabled" | "false");
    let mut room = w;
    let interrupt = busy.is_some() && take(&mut room, 3);
    let exit = !interrupt && exit && take(&mut room, 6);
    let capture = mic && take(&mut room, 3 + usize::from(interrupt || exit));
    let separate = capture || interrupt || exit;

    let mut meters = readings(data);
    let context = meters
        .first()
        .filter(|m| m.label == "CTX")
        .map_or(0, Reading::width);
    let name = if index == 1 && !shell_mode && cells(name) + usize::from(separate) + context > room
    {
        "Auto"
    } else {
        name
    };
    let show_mode = take(&mut room, cells(name) + usize::from(separate));
    let mut n = usize::from(context > 0 && take(&mut room, context));
    let shell = data["shell_allowed"] == true
        && !shell_mode
        && !matches!(index, 3 | 4)
        && show_mode
        && take(&mut room, cells(" · Shell allowed"));
    let detail = busy.unwrap_or("");
    let mut controls = follow_controls(detail, &mut room, true);
    for metric in &meters[n..] {
        if !take(&mut room, metric.width()) {
            break;
        }
        n += 1;
    }
    meters.truncate(n);
    if controls.width > 0 {
        append(&mut controls, follow_controls(detail, &mut room, false));
    }

    let mut row = Row::default();
    if show_mode {
        row.push(name, mode_ink);
        if index != 5 && !shell_mode && !interrupt && !exit && take(&mut room, " (SHIFT+TAB)".len())
        {
            row.push(" (", Ink::Muted);
            control(
                &mut row,
                "SHIFT+TAB",
                if take(&mut room, " to cycle".len()) {
                    " to cycle)"
                } else {
                    ")"
                },
            );
        }
        if shell {
            row.push(" · Shell allowed", Ink::Warn);
        }
        if separate {
            row.push(" ", Ink::Muted);
        }
    }
    if capture {
        if recording {
            let key = crate::input::ptt_key(data).label;
            if take(&mut room, cells("●  ( stop)") + cells(&key)) {
                row.push("● REC", Ink::Danger);
                row.push(" (", Ink::Muted);
                control(&mut row, &key, " stop)");
            } else {
                row.push("REC", Ink::Danger);
            }
        } else {
            let voice = single_line(voice);
            if take(&mut room, cells(&voice) + 3) {
                row.push(&format!("● MIC:{voice}"), Ink::Danger);
            } else {
                row.push("MIC", Ink::Danger);
            }
        }
        if interrupt || exit {
            row.push(" ", Ink::Muted);
        }
    }
    if interrupt {
        control(
            &mut row,
            "ESC",
            if take(&mut room, " to interrupt".len()) {
                " to interrupt"
            } else {
                ""
            },
        );
        if controls.width > 0 {
            append(&mut row, controls);
        } else if !detail.is_empty() && !detail.starts_with("ENTER ") && room >= 5 {
            let text = fit(detail, room - 2);
            row.push("  ", Ink::Muted);
            row.push(&text, Ink::Muted);
            room -= 2 + cells(&text);
        }
    } else if exit {
        if take(&mut room, "Press  again to exit".len()) {
            row.push("Press ", Ink::Muted);
            control(&mut row, "CTRL+C", " again to exit");
        } else {
            control(
                &mut row,
                "CTRL+C",
                if take(&mut room, 5) { " exit" } else { "" },
            );
        }
    }
    for m in &mut meters {
        if let Some(full) = m.full.take()
            && take(&mut room, full.len() - m.percent.len())
        {
            m.percent = full;
        }
    }
    if busy.is_none() && !exit && show_mode {
        project(&mut row, data, &mut room);
    }
    append_meters(&mut row, &meters, room);
    row
}

fn status(data: &Value, w: usize) -> Vec<Row> {
    let mut fields = vec![];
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
        ("Number format", "number_format"),
        ("Spotify", "spotify_linked"),
        ("CI", "ci"),
        ("Revision", "revision"),
        ("Test declarations", "declarations"),
        ("Tests", "tests"),
        ("Media", "media_dir"),
        ("Config", "config_file"),
        ("Audit", "audit_file"),
    ] {
        let value = match key {
            "spotify_linked" => match data[key].as_bool() {
                Some(true) => "Connected",
                Some(false) => "Disconnected",
                None => "Unknown",
            }
            .into(),
            "title" if field(data, key).is_empty() => "New session".into(),
            "declarations" if data[key].is_u64() => data[key].to_string(),
            "mode" if !field(data, key).is_empty() => MODES[mode(data)].1.into(),
            "time_format" | "gateway" | "model" if field(data, key).is_empty() => "Unknown".into(),
            _ => single_line(field(data, key)),
        };
        if !value.is_empty() {
            fields.push((label.to_owned(), value, Ink::Plain));
        }
    }
    for m in readings(data) {
        fields.push((m.label, m.full.unwrap_or(m.percent), m.ink));
    }
    let mut rows = vec![];
    let column = fields.iter().map(|(key, ..)| cells(key)).max().unwrap_or(0) + 2;
    for (key, value, ink) in fields {
        if w >= 44 {
            let stop = (w / 3).clamp(column + 2, 22);
            for (index, part) in Row::new(&value, ink)
                .wrap(w - stop, "", ink)
                .into_iter()
                .enumerate()
            {
                let mut row = Row::new("  ", Ink::Muted);
                if index == 0 {
                    row.push(&key, Ink::Muted);
                }
                row.push(&" ".repeat(stop - row.width), Ink::Muted);
                append(&mut row, part);
                rows.push(row);
            }
        } else if column + cells(&value) <= w {
            let mut row = Row::new(&key, Ink::Muted);
            row.push(&" ".repeat(column - row.width), Ink::Muted);
            row.push(&value, ink);
            rows.push(row);
        } else {
            rows.extend(Row::new(&key, Ink::Muted).wrap(w, "", Ink::Muted));
            rows.extend(Row::new(&value, ink).wrap(w, "  ", ink));
        }
    }
    rows
}

fn amount(n: u64, bytes: bool) -> String {
    let x = n as f64;
    if bytes {
        match n {
            1_000_000_000.. => format!("{:.2} GB", x / 1e9),
            1_000_000.. => format!("{:.1} MB", x / 1e6),
            1_000.. => format!("{:.1} KB", x / 1e3),
            _ => format!("{n} B"),
        }
    } else if n >= 1_000_000 {
        format!("{:.2}M", x / 1e6)
    } else if n >= 1_000 {
        format!("{:.1}k", x / 1e3)
    } else {
        n.to_string()
    }
}

fn meter(row: &mut Row, ratio: f64, size: usize, ink: Ink) {
    let ticks = ((ratio.min(1.) * size as f64 * 8.).round() as usize).max(usize::from(ratio > 0.));
    let partial = ["", "▏", "▎", "▍", "▌", "▋", "▊", "▉"][ticks % 8];
    row.push(&"█".repeat(ticks / 8), ink);
    row.push(partial, ink);
    row.push(&"░".repeat(size - ticks.div_ceil(8)), Ink::Muted);
}

fn reset_time(value: &Value, mode: &str) -> Option<Row> {
    let epoch = value["resets_at"]
        .as_f64()
        .or_else(|| value["resets"].as_f64())?;
    if epoch <= 0. {
        return None;
    }
    let local = jiff::Timestamp::from_second(epoch as i64)
        .ok()?
        .to_zoned(jiff::tz::TimeZone::system());
    let mut row = Row::new("Resets ", Ink::Muted);
    let today = jiff::Zoned::now().date();
    let date = local.date();
    if date != today {
        let prefix = if (1..7).contains(&(date - today).get_days()) {
            date.strftime("%a").to_string()
        } else {
            date.to_string()
        };
        row.push(&format!("{prefix} "), Ink::Plain);
    }
    row.push(&clock(local.hour(), local.minute(), mode), Ink::Plain);
    Some(row)
}

fn window(data: &Value, key: &str, label: &str, bytes: bool, w: usize, compact: bool) -> Vec<Row> {
    let value = &data["usage"][key];
    let mut row = Row::new(label, Ink::Bold);
    let column = if !compact {
        w - "99.99M / 99.99M tokens".len()
    } else {
        12
    };
    let limit = value["limit"].as_u64();
    let Some(used) = value["used"]
        .as_u64()
        .filter(|_| limit.is_some() || value["limit"].is_null())
    else {
        row.push(&" ".repeat(column - row.width), Ink::Muted);
        row.push("Unavailable", Ink::Muted);
        return row.wrap(w, "", Ink::Muted);
    };
    let limit = limit.filter(|&n| n > 0);
    let ratio = limit.map(|n| used as f64 / n as f64);
    let pct = 100. * ratio.unwrap_or_default();
    let ink = if pct < 80. { Ink::Plain } else { tone(pct) };
    let shown = |n| crate::figures(&amount(n, bytes), field(data, "number_format"));
    let mut figures = Row::new(&shown(used), ink);
    if let Some(max) = limit {
        figures.push(" / ", Ink::Muted);
        figures.push(&shown(max), Ink::Plain);
    }
    if !bytes {
        figures.push(
            if used == 1 && limit.is_none() {
                " token"
            } else {
                " tokens"
            },
            Ink::Muted,
        );
    }
    let mut summary = Row::default();
    if ratio.is_some() {
        let percent = if pct > 0. && pct < 1. {
            "<1%".into()
        } else {
            format!("{pct:.0}%")
        };
        summary.push(&percent, ink);
        summary.push(" used", Ink::Muted);
    } else {
        summary.push("Unlimited", Ink::Muted);
    }
    let column = column.min(w.saturating_sub(figures.width)).max(12);
    let compact = compact || figures.width + column > w;
    row.push(&" ".repeat(column - row.width), Ink::Muted);
    let (first, second) = if compact {
        (summary, figures)
    } else {
        (figures, summary)
    };
    append(&mut row, first);
    let mut rows = row.wrap(w, "", Ink::Plain);
    let mut line = Row::default();
    // Reserve a common value column even on tracks without a limit.
    let track = if compact {
        w.saturating_sub("99.99M / 99.99M tokens".len() + 2).min(8)
    } else {
        column - 2
    };
    let track = track.min(w.saturating_sub(second.width + 2));
    if data["plain"] != true && track >= 4 && (ratio.is_some() || data["usage"]["tier"] == "T0") {
        meter(&mut line, ratio.unwrap_or_default(), track, ink);
        line.push("  ", Ink::Muted);
    } else {
        let indent = if ratio.is_none() && !compact {
            0
        } else {
            track + 2
        };
        if second.width + indent <= w {
            line.push(&" ".repeat(indent), Ink::Muted);
        }
    }
    append(&mut line, second);
    rows.extend(line.wrap(w, "", Ink::Plain));
    if limit.is_some()
        && let Some(reset) = reset_time(value, field(data, "time_format"))
    {
        rows.extend(reset.wrap(w, "", Ink::Plain));
    }
    rows
}

/// The scroll offset and both returned counts are in quota windows, not wrapped lines.
pub(crate) fn usage_page(
    data: &Value,
    w: usize,
    room: usize,
    selected: usize,
) -> (Vec<Row>, usize, usize) {
    let inset = w >= 41;
    let w = if inset { (w - 4).min(74) } else { w };
    let mut breaks = vec![];
    let usage = &data["usage"];
    let windows = [
        ("five_hours", "Five hours", false),
        ("week", "Weekly", false),
        ("upload", "Uploads", true),
        ("download", "Downloads", true),
    ];
    let windows: Vec<_> = windows
        .into_iter()
        .filter(|&(key, _, bytes)| !bytes || usage.get(key).is_some())
        .collect();
    let total = windows.len();
    let selected = selected.min(total - 1);
    let mut rows = vec![];
    let mut visible = 0;
    let mut transfers = false;
    for &(key, label, bytes) in &windows[selected..] {
        let mut group = window(data, key, label, bytes, w, !inset);
        if visible > 0 && rows.len() + group.len() > room {
            break;
        }
        let mut headings = vec![];
        if bytes && !transfers {
            headings.push(Row::new(
                &fit(
                    if w >= 34 {
                        "Hourly transfers (cloud workspace)"
                    } else {
                        "Hourly transfers"
                    },
                    w,
                ),
                Ink::Active,
            ));
            transfers = true;
        }
        if visible == 0 {
            let tier = single_line(field(usage, "tier"));
            let paused = usage["paused"] == true;
            let mut heading = Row::new("Token usage", Ink::Active);
            if !tier.is_empty() {
                heading.push(&format!(" ({tier})"), Ink::Active);
            }
            if paused {
                heading.push("  Paused", Ink::Warn);
            }
            if !bytes && heading.width <= w && group.len() + headings.len() < room {
                headings.insert(0, heading);
            } else {
                let first = &mut group[0];
                if paused && first.width + 8 <= w {
                    first.push("  Paused", Ink::Warn);
                }
                if !tier.is_empty() && first.width + 1 + cells(&tier) <= w {
                    first.push(&format!(" {tier}"), Ink::Active);
                }
            }
        }
        if rows.len() + group.len() + headings.len() <= room {
            if !headings.is_empty() && !rows.is_empty() {
                breaks.push(rows.len());
            }
            rows.extend(headings);
        }
        if !rows.is_empty() {
            breaks.push(rows.len());
        }
        rows.extend(group.into_iter().take(room - rows.len()));
        visible += usize::from(room > 0);
        if rows.len() == room {
            break;
        }
    }
    if inset {
        for row in &mut rows {
            let mut padded = Row::new("  ", Ink::Plain);
            append(&mut padded, std::mem::take(row));
            *row = padded;
        }
    }
    // Remove whitespace before sacrificing a complete window on short screens.
    for index in breaks.into_iter().take(room - rows.len()).rev() {
        rows.insert(index, Row::default());
    }
    (rows, visible, total)
}

pub(crate) fn panel(data: &Value, tab: usize, w: usize) -> Vec<Row> {
    if let Some(display) = data[if tab == 0 {
        "status_text"
    } else {
        "usage_text"
    }]
    .as_str()
    {
        Row::new(&clean(display), Ink::Plain).wrap(w, "  ", Ink::Plain)
    } else if tab == 0 {
        status(data, w)
    } else if data["usage"].is_object() {
        usage_page(data, w, usize::MAX, 0).0
    } else {
        Row::new("Loading usage…", Ink::Muted).wrap(w, "  ", Ink::Muted)
    }
}

#[cfg(test)]
#[path = "status_tests.rs"]
mod tests;
