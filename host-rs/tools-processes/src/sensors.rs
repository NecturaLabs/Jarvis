//! What this PC is and how busy it is, as Linux says it in `/proc` and `/sys`.
//!
//! No program is started. What a file does not say is left out.

use std::{
    fs,
    path::{Path, PathBuf},
    str::FromStr,
};

use jarvis_tools_web::text::{is_space, strip};

const PROCESSOR_SENSORS: [&str; 3] = ["k10temp", "coretemp", "zenpower"];
/// Of a sensor's temperatures, the ones that are meant, the first of them first.
const PROCESSOR_LABELS: [&str; 3] = ["Tctl", "Tdie", "Package id 0"];
const CARD_LABELS: [&str; 2] = ["junction", "edge"];

/// The graphics card with the most memory: the one that models and games run on.
#[derive(Clone, Debug, PartialEq)]
pub struct Card {
    pub busy: Option<i64>,
    /// Bytes of its memory.
    pub used: Option<u64>,
    pub total: u64,
    pub degrees: Option<f64>,
}

/// Bytes of memory and of swap.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Memory {
    pub total: Option<u64>,
    pub available: Option<u64>,
    pub swap_total: Option<u64>,
    pub swap_free: Option<u64>,
}

/// Ticks of all processors since the PC started.
#[derive(Clone, Copy, Debug)]
pub struct Ticks {
    idle: u64,
    total: u64,
}

impl Ticks {
    pub fn read(processes: &Path) -> Option<Self> {
        const IDLE: [usize; 2] = [3, 4]; // with nothing to do, and waiting for a disk
        const COUNTED: usize = 8; // those after them are in the first ones already
        let stat = read(&processes.join("stat"))?;
        let ticks: Vec<u64> = words(stat.lines().next()?.strip_prefix("cpu ")?)
            .map(|ticks| ticks.parse().ok())
            .collect::<Option<_>>()?;
        Some(Self {
            idle: ticks.get(IDLE[0])? + ticks.get(IDLE[1])?,
            total: ticks.iter().take(COUNTED).sum(),
        })
    }

    /// How busy the processor was `since`, in percent with one decimal.
    #[expect(clippy::cast_precision_loss, reason = "no PC runs for so many ticks")]
    pub fn busy(self, since: Self) -> Option<f64> {
        let passed = self
            .total
            .checked_sub(since.total)
            .filter(|ticks| *ticks > 0)?;
        let idle = self.idle as f64 - since.idle as f64;
        let busy = (1.0 - idle / passed as f64).clamp(0.0, 1.0) * 100.0;
        format!("{busy:.1}").parse().ok()
    }
}

impl Memory {
    pub fn read(processes: &Path) -> Self {
        let mut memory = Self::default();
        let sizes = read(&processes.join("meminfo")).unwrap_or_default();
        for line in sizes.lines() {
            let (name, size) = line.split_once(':').unwrap_or((line, ""));
            let kept = match name {
                "MemTotal" => &mut memory.total,
                "MemAvailable" => &mut memory.available,
                "SwapTotal" => &mut memory.swap_total,
                "SwapFree" => &mut memory.swap_free,
                _ => continue,
            };
            let size = words(size).next().and_then(|size| size.parse::<u64>().ok());
            *kept = size.map(|kibibytes| kibibytes * 1024).or(*kept);
        }
        memory
    }

    pub fn used(&self) -> Option<u64> {
        Some(self.total?.saturating_sub(self.available?))
    }
}

/// The processor's name as the system has it. It is not to be shown as it is.
pub fn model(processes: &Path) -> String {
    let about = read(&processes.join("cpuinfo")).unwrap_or_default();
    let named = about.lines().find_map(|line| {
        let (key, value) = line.split_once(':')?;
        (strip(key) == "model name").then(|| strip(value).to_owned())
    });
    named.unwrap_or_default()
}

/// Seconds since the PC started.
pub fn up(processes: &Path) -> Option<f64> {
    let up = read(&processes.join("uptime"))?;
    words(&up).next()?.parse().ok()
}

/// Whether more work has waited over the last minute than the processor's threads can run.
///
/// The load counts tasks that wait for a disk as well, so alone it would call a processor with nothing to do
/// swamped, beside a share that hangs. It must be high, and so must the tasks that can run right now.
pub fn is_swamped(processes: &Path, threads: u32) -> bool {
    let load = read(&processes.join("loadavg")).unwrap_or_default();
    let mut fields = words(&load);
    let minute = fields.next().and_then(|load| load.parse::<f64>().ok());
    let runnable = fields
        .nth(2)
        .and_then(|tasks| tasks.split('/').next()?.parse::<u64>().ok());
    let is_more = |load: f64| threads > 0 && load > f64::from(threads);
    minute.is_some_and(is_more) && runnable.is_some_and(|tasks| tasks > threads.into())
}

/// The processor's temperature in degrees Celsius.
pub fn processor_degrees(system: &Path) -> Option<f64> {
    let is_its = |folder: &PathBuf| {
        let name = read(&folder.join("name"));
        name.is_some_and(|name| PROCESSOR_SENSORS.contains(&name.as_str()))
    };
    let sensors = sorted(&system.join("class/hwmon"));
    degrees(&sensors.into_iter().find(is_its)?, &PROCESSOR_LABELS)
}

/// The folder of the graphics card with the most memory.
pub fn main_card(system: &Path) -> Option<PathBuf> {
    largest(system).map(|(_, device)| device)
}

fn largest(system: &Path) -> Option<(u64, PathBuf)> {
    let mut best: Option<(u64, PathBuf)> = None;
    for folder in sorted(&system.join("class/drm")) {
        let is_card = folder
            .file_name()
            .is_some_and(|name| name.to_string_lossy().starts_with("card"));
        if !is_card {
            continue;
        }
        let device = folder.join("device");
        let total = number(&device.join("mem_info_vram_total"));
        if let Some(total) =
            total.filter(|total| best.as_ref().is_none_or(|(most, _)| total > most))
        {
            best = Some((total, device));
        }
    }
    best
}

pub fn card(system: &Path) -> Option<Card> {
    let (total, device) = largest(system)?;
    let sensors = sorted(&device.join("hwmon"));
    Some(Card {
        busy: number(&device.join("gpu_busy_percent")),
        used: number(&device.join("mem_info_vram_used")),
        total,
        degrees: sensors
            .iter()
            .find_map(|folder| degrees(folder, &CARD_LABELS)),
    })
}

/// The temperature of a sensor that has the first of these labels, in degrees Celsius.
fn degrees(folder: &Path, labels: &[&str]) -> Option<f64> {
    let found: Vec<(String, f64)> = sorted(folder)
        .iter()
        .filter_map(|file| {
            let name = file.file_name()?.to_str()?;
            let number_of = name.strip_prefix("temp")?.strip_suffix("_label")?;
            let label = read(file)?;
            let thousandths: i32 = number(&folder.join(format!("temp{number_of}_input")))?;
            Some((label, f64::from(thousandths) / 1000.0))
        })
        .collect();
    let labelled = |label: &&str| found.iter().find(|(name, _)| name == label);
    labels
        .iter()
        .find_map(labelled)
        .map(|(_, degrees)| *degrees)
}

/// What is in a folder, in the order of the names.
fn sorted(folder: &Path) -> Vec<PathBuf> {
    let found = fs::read_dir(folder).into_iter().flatten().flatten();
    let mut found: Vec<_> = found.map(|entry| entry.path()).collect();
    found.sort();
    found
}

fn words(text: &str) -> impl Iterator<Item = &str> {
    text.split(is_space).filter(|word| !word.is_empty())
}

fn read(file: &Path) -> Option<String> {
    let text = fs::read_to_string(file).ok()?;
    Some(strip(&text).to_owned())
}

fn number<T: FromStr>(file: &Path) -> Option<T> {
    read(file)?.parse().ok()
}
