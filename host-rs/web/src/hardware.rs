//! What the page's Diagnostics say of this PC: its processor, memory and graphics card, read from
//! `/proc` and `/sys` by nobody more often than every second and a half.

use std::{
    fs,
    path::Path,
    sync::{LazyLock, Mutex, PoisonError},
    time::{Duration, Instant},
};

use jarvis_tools_processes::{
    bounded::within,
    sensors::{self, Card, Memory, Ticks},
};
use regex_lite::Regex;
use serde_json::{Value, json};

use crate::words::{split, strip};

const PROCESSES: &str = "/proc";
const SYSTEM: &str = "/sys";
const FRESH: Duration = Duration::from_millis(1500);
/// How long the graphics driver has, which can hang for good. The card is left out then.
const PATIENCE: Duration = Duration::from_secs(1);
/// The names of AMD's cards by device and revision, and those of every PCI device.
const AMD_NAMES: &str = "/usr/share/libdrm/amdgpu.ids";
const PCI_NAMES: [&str; 2] = ["/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids"];
const AMD: &str = "0x1002";

#[derive(Default)]
pub struct Hardware(Mutex<Option<Looked>>);

struct Looked {
    at: Instant,
    ticks: Option<Ticks>,
    /// Names do not change while this program runs.
    processor: Value,
    card: Option<String>,
    said: Value,
}

impl Hardware {
    /// What was read last, or what is read now when that is old.
    pub fn now(&self) -> Value {
        let mut looked = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(last) = &*looked
            && last.at.elapsed() < FRESH
        {
            return last.said.clone();
        }
        let next = look(looked.take(), Path::new(PROCESSES), Path::new(SYSTEM));
        looked.insert(next).said.clone()
    }
}

fn look(last: Option<Looked>, processes: &Path, system: &Path) -> Looked {
    let (mut processor, card, before) = match last {
        Some(last) => (last.processor, last.card, last.ticks),
        // How busy it is takes two looks: here they are as close as in the Python server.
        None => (processor(processes), None, Ticks::read(processes)),
    };
    let ticks = Ticks::read(processes);
    let tenths = |degrees: f64| (degrees * 10.0).round_ties_even() / 10.0;
    processor["percent"] = ticks
        .zip(before)
        .and_then(|(now, before)| now.busy(before))
        .into();
    processor["temp_c"] = sensors::processor_degrees(system).map(tenths).into();
    let memory = Memory::read(processes);
    let folder = system.to_owned();
    let seen = within("the card for Diagnostics", PATIENCE, move || {
        let name = card.unwrap_or_else(|| card_name(&folder));
        (name, sensors::card(&folder))
    });
    let (card, now) = seen.unzip();
    let shown = now.flatten().map(|now: Card| {
        json!({
            "name": card,
            "percent": now.busy,
            "vram_used": now.used,
            "vram_total": now.total,
            "temp_c": now.degrees.map(tenths),
        })
    });
    Looked {
        at: Instant::now(),
        ticks: ticks.or(before),
        said: json!({
            "cpu": processor,
            "ram": {"used": memory.used(), "total": memory.total},
            "gpu": shown,
        }),
        processor,
        card,
    }
}

fn read(file: &Path) -> String {
    let text = fs::read_to_string(file).unwrap_or_default();
    strip(&text).to_owned()
}

/// Its name, threads and cores.
fn processor(processes: &Path) -> Value {
    let about = read(&processes.join("cpuinfo"));
    let cores = about.lines().find_map(|line| {
        let (name, cores) = line.split_once(':')?;
        (strip(name) == "cpu cores").then(|| strip(cores).parse::<u32>().ok())?
    });
    json!({
        "name": short(&sensors::model(processes)),
        "threads": std::thread::available_parallelism().map_or(0, usize::from),
        "cores": cores.unwrap_or_default(),
    })
}

/// A processor's name without its maker's marks, cores and clock.
fn short(model: &str) -> String {
    static NOISE: LazyLock<Regex> = LazyLock::new(|| {
        let noise = r"(?i)\((?:R|TM)\)|[®™]|\bCPU @ .*$|\b\d+-Core Processor\b|\bProcessor\b|\bwith Radeon Graphics\b";
        Regex::new(noise).expect("the pattern is a pattern")
    });
    let short = NOISE.replace_all(model, " ");
    split(&short).collect::<Vec<_>>().join(" ")
}

/// The name of the card with the most memory, or "".
fn card_name(system: &Path) -> String {
    let Some(device) = sensors::main_card(system) else {
        return String::new();
    };
    let said = |name: &str| read(&device.join(name));
    let plain = |name: &str| {
        let number = said(name).to_lowercase();
        number.strip_prefix("0x").unwrap_or(&number).to_owned()
    };
    let named = said("product_name");
    if !named.is_empty() {
        return named;
    }
    let (vendor, number) = (plain("vendor"), plain("device"));
    let of_amd = (said("vendor").to_lowercase() == AMD)
        .then(|| amd_name(&read(Path::new(AMD_NAMES)), &number, &plain("revision")))
        .flatten();
    let of_any = || {
        let mut lists = PCI_NAMES.iter().map(|list| read(Path::new(list)));
        lists.find_map(|list| pci_name(&list, &vendor, &number))
    };
    of_amd.or_else(of_any).unwrap_or_default()
}

fn amd_name(list: &str, device: &str, revision: &str) -> Option<String> {
    let lines = list.lines().filter(|line| !line.starts_with('#'));
    let mut named = lines.filter_map(|line| {
        let mut parts = line.splitn(3, ',').map(strip);
        let (its, of, name) = (parts.next()?, parts.next()?, parts.next()?);
        let is_it = its.to_lowercase() == device && of.to_lowercase() == revision;
        (is_it && !name.is_empty()).then(|| name.to_owned())
    });
    named.next()
}

fn pci_name(list: &str, vendor: &str, device: &str) -> Option<String> {
    if vendor.is_empty() || device.is_empty() {
        return None;
    }
    let mut lines = list
        .lines()
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .skip_while(|line| !line.to_lowercase().starts_with(&format!("{vendor} ")));
    lines.next()?;
    let devices = lines.take_while(|line| line.starts_with('\t'));
    let mut named = devices.filter_map(|line| {
        let line = line[1..].split_once(' ')?;
        (line.0.to_lowercase() == device).then(|| strip(line.1).to_owned())
    });
    named.next()
}

#[cfg(test)]
mod tests {
    use rustix::fs::{CWD, FileType, Mode, mknodat};

    use super::*;

    #[test]
    fn a_driver_that_hangs_costs_its_card_and_one_wait() {
        let pc = std::env::temp_dir().join(format!("jarvis-web-pc-{}", std::process::id()));
        let card = pc.join("class/drm/card0/device");
        fs::create_dir_all(&card).unwrap();
        fs::write(card.join("mem_info_vram_total"), "1000\n").unwrap();
        fs::write(card.join("product_name"), "A card\n").unwrap();
        let first = look(None, &pc, &pc);
        assert_eq!(first.said["gpu"]["name"], "A card");
        assert_eq!(first.said["gpu"]["vram_total"], 1000);

        let pipe = card.join("gpu_busy_percent"); // nobody ever writes to it
        mknodat(CWD, &pipe, FileType::Fifo, Mode::RUSR, 0).unwrap();
        let began = Instant::now();
        let mut looked = look(Some(first), &pc, &pc);
        for _ in 0..5 {
            assert_eq!(looked.said["gpu"], Value::Null);
            looked = look(Some(looked), &pc, &pc);
        }
        assert!(began.elapsed() < PATIENCE * 2);
        fs::remove_dir_all(&pc).unwrap();
    }

    #[test]
    fn names_are_short_and_from_the_right_line() {
        for (model, name) in [
            (
                "AMD Ryzen 7 9800X3D 8-Core Processor",
                "AMD Ryzen 7 9800X3D",
            ),
            (
                "Intel(R) Core(TM) i7-8700K CPU @ 3.70GHz",
                "Intel Core i7-8700K",
            ),
            (
                "AMD Ryzen 5 5600G with Radeon Graphics",
                "AMD Ryzen 5 5600G",
            ),
        ] {
            assert_eq!(short(model), name);
        }
        let list = "# names\n1.0.0\n744C, C8, One\n744C,\tCC,\tTwo, of many\n";
        assert_eq!(
            amd_name(list, "744c", "cc").as_deref(),
            Some("Two, of many")
        );
        assert_eq!(amd_name(list, "744c", "ff"), None);
        let list = "0001  First\n\t744c  Wrong\n1002  AMD\n\t0001  Other\n\t744c  Navi 31\n\t\t0001 0002  Board\n1003  Next\n\t9999  Not its\n";
        assert_eq!(pci_name(list, "1002", "744c").as_deref(), Some("Navi 31"));
        assert_eq!(pci_name(list, "1002", "9999"), None);
        assert_eq!(pci_name(list, "", "744c"), None);
    }
}
