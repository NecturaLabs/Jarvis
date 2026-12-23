//! The words of `pc_stats`: for the model, spoken, and laid out for a window.

use std::path::PathBuf;

use jarvis_disks::{Drive, Health, NO_DRIVES, Unknown, Warning, line, summary};
use serde::{Deserialize, Serialize};
use unicode_properties::{GeneralCategory, UnicodeGeneralCategory as _};

use jarvis_tools_web::text::{cut, is_space, one_line, strip};

use crate::{
    disks::Disk,
    facts::{FACTS, say},
    programs::Use,
    sensors::{Card, Memory},
};

const MEBIBYTE: u64 = 1 << 20;
const GIBIBYTE: u64 = 1 << 30; // shown as "GB", the unit people say

#[derive(Deserialize)]
pub struct Asked {
    /// Whether to name the programs that use the most.
    #[serde(default = "yes")]
    pub programs: bool,
    /// Which part the user asked about. Its figure is the one that is said.
    about: Option<Part>,
}

fn yes() -> bool {
    true
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Part {
    Cpu,
    Memory,
    Graphics,
    Disks,
    DiskHealth,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Unit {
    Celsius,
    Fahrenheit,
}

pub struct Figures {
    pub model: String,
    pub threads: u32,
    /// Percent.
    pub busy: Option<f64>,
    /// Celsius, whatever unit it is given in.
    pub degrees: Option<f64>,
    pub is_swamped: bool,
    pub memory: Memory,
    pub card: Option<Card>,
    pub programs: Vec<Use>,
    pub disks: Vec<Disk>,
    /// The names of the disks to tell of, each with where it is mounted: two may be one file system.
    pub places: Vec<(String, PathBuf)>,
    pub drives: Result<Vec<Drive>, Unknown>,
    pub up: Option<f64>,
}

#[derive(Debug, Serialize)]
pub struct Report {
    text: String,
    /// Empty when nothing that was asked for is known.
    spoken: String,
    /// Empty with `outside`, too.
    written: String,
    /// Whether it names programs or drives. What those call themselves is somebody else's words.
    outside: bool,
}

/// What is near its limit first, or that nothing is, then the figures. The model reads them in words.
pub fn report(asked: &Asked, figures: &Figures, unit: Unit) -> Report {
    let head = figures.head();
    let mut measured = figures.load(unit);
    let programs = if asked.programs {
        most(&figures.programs)
    } else {
        Vec::new()
    };
    let drives = figures.told_drives(asked.about);
    let outside = !programs.is_empty() || !drives.is_empty();
    measured.extend(programs);
    measured.extend(figures.disks.iter().map(disk));
    measured.extend(figures.up.map(|up| told("up", &[("time", &time(up))])));

    let strained = figures.strained(unit);
    let is_measured = !measured.is_empty();
    let verdict = if !strained.is_empty() {
        told("worth", &[("what", &strained.join("; "))])
    } else if is_measured {
        told("well", &[])
    } else {
        String::new() // nothing is known to be well
    };
    measured.extend(figures.health(asked.about, &drives, unit));
    let lines: Vec<String> = std::iter::once(head).chain(measured).collect();
    let details: Vec<String> = lines.iter().map(|line| in_words(line)).collect();
    let details = details.join("\n");
    let text = if verdict.is_empty() {
        details
    } else {
        format!("{verdict}\n{}\n{details}", told("details", &[]))
    };
    let spoken = spoken(&strained, &figures.asked(asked.about, unit));
    let written = if outside || spoken.is_empty() {
        String::new()
    } else {
        written(&verdict, &lines)
    };
    Report {
        text,
        spoken,
        written,
        outside,
    }
}

impl Figures {
    /// What the PC is.
    fn head(&self) -> String {
        let mut model = safe(&self.model);
        if model.is_empty() {
            model = told("processor", &[]);
        }
        if self.threads > 0 {
            let threads = told("threads", &[("count", &self.threads.to_string())]);
            model = format!("{model} {threads}");
        }
        let mut parts = vec![model];
        let card = self.card.as_ref().map(|card| card.total);
        for (what, size) in [("ram", self.memory.total), ("vram", card)] {
            let size = size.filter(|size| *size > 0);
            parts.extend(size.map(|size| told(what, &[("size", &gigabytes(size))])));
        }
        told("pc", &[("parts", &parts.join(", "))])
    }

    fn load(&self, unit: Unit) -> Vec<String> {
        let mut lines = Vec::new();
        let mut cpu = Vec::new();
        cpu.extend(
            self.busy
                .map(|busy| told("busy", &[("percent", &whole(busy))])),
        );
        cpu.extend(self.degrees.map(|degrees| unit.shown(degrees)));
        if self.is_swamped {
            cpu.push(told("swamped", &[("count", &self.threads.to_string())]));
        }
        if !cpu.is_empty() {
            lines.push(told("cpu", &[("parts", &cpu.join(", "))]));
        }
        if let Some((used, total)) = self.used() {
            let free = gigabytes(total.saturating_sub(used));
            lines.push(of("memory", used, total, &[("free", &free)]));
        }
        lines.extend(self.card.as_ref().and_then(|card| card_line(card, unit)));
        if let (Some(total @ 1..), Some(free)) = (self.memory.swap_total, self.memory.swap_free) {
            lines.push(of("swap", total.saturating_sub(free), total, &[]));
        }
        lines
    }

    /// Bytes of memory that are used, and of all.
    fn used(&self) -> Option<(u64, u64)> {
        let total = self.memory.total.filter(|total| *total > 0)?;
        Some((self.memory.used()?, total))
    }

    /// What is near its limit, each with the figure that says so.
    fn strained(&self, unit: Unit) -> Vec<String> {
        let limits = &FACTS.stats;
        let hot = |what, degrees: Option<f64>| {
            let degrees = degrees.filter(|degrees| *degrees >= limits.hot_c);
            degrees.map(|degrees| told(what, &[("degrees", &unit.said(degrees))]))
        };
        let full = |used: u64, total: u64| {
            total > 0 && as_float(used) >= limits.nearly_full * as_float(total)
        };
        let filled = |what, (used, total)| {
            full(used, total).then(|| told(what, &[("percent", &percent(used, total))]))
        };
        let mut found = Vec::new();
        found.extend(hot("cpu_hot", self.degrees));
        found.extend(self.is_swamped.then(|| told("cpu_swamped", &[])));
        found.extend(self.used().and_then(|used| filled("memory_full", used)));
        if let Some(card) = &self.card {
            found.extend(hot("card_hot", card.degrees));
            let used = card.used.map(|used| (used, card.total));
            found.extend(used.and_then(|used| filled("vram_full", used)));
        }
        let disks = self
            .disks
            .iter()
            .filter(|disk| full(disk.space.used, disk.space.total));
        found.extend(disks.map(|disk| disk_said("disk_full", disk)));
        found.extend(self.warned().map(|(drive, warnings)| {
            let warnings: Vec<String> = warnings.iter().map(ToString::to_string).collect();
            format!("{} {}", self.name(drive), warnings.join(" and "))
        }));
        found
    }

    /// The drives that something is wrong with.
    fn warned(&self) -> impl Iterator<Item = (&Drive, Vec<Warning>)> {
        let drives = self.drives.iter().flatten().map(|drive| {
            let health = drive.health.as_ref().ok();
            (drive, health.map(Health::warnings).unwrap_or_default())
        });
        drives.filter(|(_, warnings)| !warnings.is_empty())
    }

    /// Every drive when their health was asked for, otherwise those that something is wrong with.
    fn told_drives(&self, about: Option<Part>) -> Vec<&Drive> {
        if about == Some(Part::DiskHealth) {
            return self.drives.iter().flatten().collect();
        }
        self.warned().map(|(drive, _)| drive).collect()
    }

    /// What these drives say of themselves. Without one it says why, when it was asked for.
    fn health(&self, about: Option<Part>, drives: &[&Drive], unit: Unit) -> Vec<String> {
        let line = |drive: &&Drive| line(drive, &self.label(drive), |degrees| unit.shown(degrees));
        if !drives.is_empty() || about != Some(Part::DiskHealth) {
            return drives.iter().map(line).collect();
        }
        let why = match &self.drives {
            Ok(_) => NO_DRIVES.to_owned(),
            Err(unknown) => unknown.to_string(),
        };
        vec![sentence(&[why])]
    }

    /// What the user has on a drive, when that has a name of its own.
    fn holds(&self, drive: &Drive) -> Option<&'static str> {
        let holds = |name: &str| {
            let mut places = self.places.iter();
            places.any(|(place, point)| place == name && drive.folders.contains(point))
        };
        match (holds("/"), holds("~")) {
            (true, true) => Some("the system and home disk"),
            (true, false) => Some("the system disk"),
            (false, true) => Some("the home disk"),
            (false, false) => None,
        }
    }

    /// A drive in a sentence, also spoken.
    fn name(&self, drive: &Drive) -> String {
        match (self.holds(drive), drive.model.as_str()) {
            (Some(holds), _) => holds.to_owned(),
            (None, "") => "another drive".to_owned(),
            (None, model) => format!("the drive {model}"),
        }
    }

    /// A drive at the head of its line. A folder tells two of one model apart.
    fn label(&self, drive: &Drive) -> String {
        /// Where a drive that is plugged in is mounted, by the name that it gives itself.
        const PLUGGED: [&str; 2] = ["/run/media", "/media"];
        if let Some(holds) = self.holds(drive) {
            return capital(holds.strip_prefix("the ").unwrap_or(holds));
        }
        let is_own = |folder: &&PathBuf| !PLUGGED.iter().any(|at| folder.starts_with(at));
        let folders = drive.folders.iter().filter(is_own);
        let folder = folders.min_by_key(|folder| folder.as_os_str().len());
        match folder.map(|folder| safe(&folder.to_string_lossy())) {
            Some(folder) if !folder.is_empty() => {
                capital(&told("disk_named", &[("name", &folder)]))
            }
            _ => "Drive".to_owned(),
        }
    }

    /// What is said aloud: the part that was asked about, else the processor and the memory.
    fn asked(&self, about: Option<Part>, unit: Unit) -> Vec<String> {
        let mut parts = Vec::new();
        let is_about = |part| about.is_none_or(|about| about == part);
        if is_about(Part::Cpu)
            && let Some(busy) = self.busy
        {
            let mut said = told("cpu_said", &[("percent", &whole(busy))]);
            if let Some(degrees) = self.degrees.filter(|_| about.is_some()) {
                said = format!("{said} and {}", unit.said(degrees));
            }
            parts.push(said);
        }
        if is_about(Part::Memory)
            && let Some((used, total)) = self.used()
        {
            parts.push(told("memory_said", &sizes(used, total).each()));
        }
        if about == Some(Part::Graphics)
            && let Some(card) = &self.card
            && let Some(busy) = card.busy
        {
            let mut said = told("card_said", &[("percent", &busy.to_string())]);
            if let (Some(used), total @ 1..) = (card.used, card.total) {
                let memory = told("vram_said", &sizes(used, total).each());
                said = format!("{said} {memory}");
            }
            if let Some(degrees) = card.degrees {
                said = format!("{said} and {}", unit.said(degrees));
            }
            parts.push(said);
        }
        if about == Some(Part::Disks) {
            let disks = self.disks.iter().filter(|disk| disk.space.total > 0);
            parts.extend(disks.map(|disk| disk_said("disk_said", disk)));
        }
        if about == Some(Part::DiskHealth) {
            match &self.drives {
                Ok(drives) => parts.extend(summary(drives, |drive| self.name(drive))),
                Err(unknown) => parts.push(unknown.to_string()),
            }
        }
        parts
    }
}

fn card_line(card: &Card, unit: Unit) -> Option<String> {
    let mut parts = Vec::new();
    let busy = card.busy.map(|busy| busy.to_string());
    parts.extend(busy.map(|busy| told("busy", &[("percent", &busy)])));
    if let (Some(used), total @ 1..) = (card.used, card.total) {
        parts.push(of("vram_used", used, total, &[]));
    }
    parts.extend(card.degrees.map(|degrees| unit.shown(degrees)));
    (!parts.is_empty()).then(|| told("graphics", &[("parts", &parts.join(", "))]))
}

/// The programs with the most memory, and those that kept the processor busiest.
fn most(programs: &[Use]) -> Vec<String> {
    let facts = &FACTS.stats;
    let line = |what, named: Vec<String>| {
        (!named.is_empty()).then(|| told(what, &[("programs", &named.join(", "))]))
    };
    let mut order: Vec<&Use> = programs.iter().collect();
    order.sort_by_key(|one| std::cmp::Reverse(one.memory));
    let memory = order
        .iter()
        .take(facts.top)
        .map(|one| format!("{} {}", one.name, size(one.memory)));
    let memory = line("most_memory", memory.collect());
    let mut order: Vec<&Use> = programs.iter().collect();
    order.retain(|one| one.percent >= facts.busy_percent);
    order.sort_by(|one, other| other.percent.total_cmp(&one.percent));
    let cpu = order
        .iter()
        .take(facts.top)
        .map(|one| format!("{} {}%", one.name, whole(one.percent)));
    let cpu = line("most_cpu", cpu.collect());
    memory.into_iter().chain(cpu).collect()
}

fn disk(disk: &Disk) -> String {
    let label = match disk.name.as_str() {
        "~" => told("home_disk", &[]),
        "/" => told("root_disk", &[]),
        name => told("disk_named", &[("name", &safe(name))]),
    };
    let label = capital(label.strip_prefix("the ").unwrap_or(&label));
    let (used, total) = (disk.space.used, disk.space.total);
    let sizes = sizes(used, total);
    let free = whole(as_float(total.saturating_sub(used)) / as_float(GIBIBYTE));
    let share = share(used, total);
    let with = [("disk", &*label), ("free", &free), ("share", &share)];
    told("disk", &[&with[..], &sizes.each()].concat())
}

/// A sentence's part about a disk. A voice would read "~" and "/" as signs.
fn disk_said(what: &str, disk: &Disk) -> String {
    let name = match disk.name.as_str() {
        "~" => "home_disk",
        "/" => "root_disk",
        _ => "other_disk",
    };
    let percent = percent(disk.space.used, disk.space.total);
    told(what, &[("disk", &told(name, &[])), ("percent", &percent)])
}

impl Unit {
    fn degrees(self, celsius: f64) -> String {
        whole(match self {
            Self::Celsius => celsius,
            Self::Fahrenheit => celsius * 9.0 / 5.0 + 32.0,
        })
    }

    fn shown(self, celsius: f64) -> String {
        let what = match self {
            Self::Celsius => "celsius",
            Self::Fahrenheit => "fahrenheit",
        };
        told(what, &[("degrees", &self.degrees(celsius))])
    }

    fn said(self, celsius: f64) -> String {
        let what = match self {
            Self::Celsius => "celsius_said",
            Self::Fahrenheit => "fahrenheit_said",
        };
        told(what, &[("degrees", &self.degrees(celsius))])
    }
}

fn told(what: &str, with: &[(&str, &str)]) -> String {
    say("stats", what, with)
}

/// "… of … GB used (…%)", with a decimal.
fn of(what: &str, used: u64, total: u64, more: &[(&str, &str)]) -> String {
    let (share, of) = (share(used, total), gigabytes(total));
    let used = gigabytes(used);
    let with = [("used", &*used), ("total", &of), ("share", &share)];
    told(what, &[&with[..], more].concat())
}

/// Whole gigabytes that are used, and of all.
struct Sizes([String; 2]);

fn sizes(used: u64, total: u64) -> Sizes {
    Sizes([used, total].map(|size| whole(as_float(size) / as_float(GIBIBYTE))))
}

impl Sizes {
    fn each(&self) -> [(&str, &str); 2] {
        [("used", &self.0[0]), ("total", &self.0[1])]
    }
}

fn size(bytes: u64) -> String {
    if bytes >= GIBIBYTE {
        told("gigabytes", &[("size", &gigabytes(bytes))])
    } else {
        told("megabytes", &[("size", &(bytes / MEBIBYTE).to_string())])
    }
}

fn gigabytes(bytes: u64) -> String {
    format!("{:.1}", as_float(bytes) / as_float(GIBIBYTE))
}

#[expect(clippy::cast_precision_loss, reason = "a rounded figure is shown")]
fn as_float(bytes: u64) -> f64 {
    bytes as f64
}

/// `round(value)`: half goes to the even one.
#[expect(clippy::cast_possible_truncation, reason = "far below what it holds")]
fn whole(value: f64) -> String {
    (value.round_ties_even() as i64).to_string()
}

fn percent(used: u64, total: u64) -> String {
    whole(as_float(used.saturating_mul(100)) / as_float(total))
}

fn share(used: u64, total: u64) -> String {
    if total == 0 {
        return "?".into();
    }
    format!("{}%", percent(used, total))
}

fn time(seconds: f64) -> String {
    const MINUTE: u64 = 60;
    const HOUR: u64 = 60 * MINUTE;
    const DAY: u64 = 24 * HOUR;
    #[expect(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        reason = "whole seconds since the PC started"
    )]
    let seconds = seconds as u64;
    let count = |count: u64, one, many| {
        told(
            if count == 1 { one } else { many },
            &[("count", &count.to_string())],
        )
    };
    let (days, hours) = (seconds / DAY, seconds % DAY / HOUR);
    let mut parts = Vec::new();
    if days > 0 {
        parts.push(count(days, "day", "days"));
    }
    if hours > 0 || days > 0 {
        parts.push(count(hours, "hour", "hours"));
    }
    if days == 0 {
        parts.push(count(seconds % HOUR / MINUTE, "minute", "minutes"));
    }
    parts.join(" ")
}

/// The name of a part of the PC on one line, of letters, digits and few signs. It comes from the system, so it
/// is not trusted as it is.
fn safe(name: &str) -> String {
    const SIGNS: &str = "()@.,+-_/";
    let kept = name.chars().filter_map(|c| match c {
        c if c.is_ascii_alphanumeric() || SIGNS.contains(c) => Some(c),
        c => is_space(c).then_some(' '),
    });
    let line = one_line(&kept.collect::<String>());
    strip(&cut(line, FACTS.stats.hardware)).to_owned()
}

/// A line of figures with its units in words: "12 percent", "54 degrees Celsius".
fn in_words(line: &str) -> String {
    let mut words = String::with_capacity(line.len());
    let mut before = ' ';
    for c in line.chars() {
        if c == '%' && before.general_category() == GeneralCategory::DecimalNumber {
            words.push_str(" percent");
        } else {
            words.push(c);
        }
        before = c;
    }
    for (unit, said) in &FACTS.stats.in_words {
        words = words.replace(unit, said);
    }
    words
}

/// The verdict as sentences, then the figures that were asked for.
fn spoken(strained: &[String], asked: &[String]) -> String {
    if asked.is_empty() {
        return String::new();
    }
    let verdict = if strained.is_empty() {
        told("well", &[])
    } else {
        sentence(strained)
    };
    format!("{verdict} {}", sentence(asked))
}

fn sentence(parts: &[String]) -> String {
    let joined = match parts {
        [first @ .., last] if !first.is_empty() => format!("{} and {last}", first.join(", ")),
        parts => parts.concat(),
    };
    capital(&joined) + "."
}

fn capital(text: &str) -> String {
    let mut rest = text.chars();
    let first = rest.next().map(char::to_uppercase);
    first.into_iter().flatten().chain(rest).collect()
}

/// The verdict, each figure as a point of a list by its label, and the rest.
fn written(verdict: &str, lines: &[String]) -> String {
    let (mut points, mut rest) = (Vec::new(), Vec::new());
    for line in lines {
        match line.split_once(": ") {
            Some((label, value)) => {
                let value = value.strip_suffix('.').unwrap_or(value);
                points.push(format!("- **{label}**: {value}"));
            }
            None => rest.push(line.as_str()),
        }
    }
    let parts = [verdict.to_owned(), points.join("\n"), rest.join(" ")];
    let parts: Vec<String> = parts.into_iter().filter(|part| !part.is_empty()).collect();
    parts.join("\n\n")
}
