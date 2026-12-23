//! `pc_stats`: what this PC is and how busy it is.
//!
//! Each part is read on a thread of its own: a graphics driver, a file system or a process that hangs leaves
//! its own figures out, and the others are given.

use std::{
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};

use jarvis_disks::Unknown;
use serde::Deserialize;

use crate::{
    Pc, Place,
    bounded::{begin, within},
    disks::Disk,
    facts::FACTS,
    programs::{Use, uses},
    report::{Asked, Figures, Report, Unit, report},
    sensors::{self, Memory, Ticks},
};

/// How long the drives are asked for their health: less than the rest, so that what came in time is told of.
const DRIVES: Duration = Duration::from_secs(2);

/// Where the figures are, and how the user reads a temperature.
#[derive(Deserialize)]
pub struct Setting {
    /// `/sys`.
    system: PathBuf,
    /// The list of this process's mounts.
    mounts: PathBuf,
    /// Folders on the disks to tell of, each with the name of its disk.
    disks: Vec<(String, PathBuf)>,
    /// How many threads the processor runs at once. 0: not known.
    threads: u32,
    unit: Unit,
}

/// What `/proc` says of the whole PC.
struct Whole {
    model: String,
    memory: Memory,
    up: Option<f64>,
    is_swamped: bool,
}

pub fn stats(asked: &Asked, place: &Place, setting: &Setting, pc: &Arc<dyn Pc>) -> Report {
    let facts = &FACTS.stats;
    let time = Duration::from_secs_f64(facts.within_s);
    let threads = setting.threads;
    let ticks = || {
        let processes = place.processes.clone();
        move || Ticks::read(&processes)
    };
    // Begun first, so that it is done while the processor is measured.
    let asks = pc.clone();
    let drives = begin("drives", move || asks.drives(DRIVES));
    let before = within("ticks", time, ticks()).flatten();
    pc.pause(Duration::from_secs_f64(facts.cpu_sample_s));
    let until = Instant::now() + time;
    let after = begin("ticks", ticks()).by(until).flatten();

    let processes = place.processes.clone();
    let whole = begin("whole", move || Whole {
        model: sensors::model(&processes),
        memory: Memory::read(&processes),
        up: sensors::up(&processes),
        is_swamped: sensors::is_swamped(&processes, threads),
    });
    let system = setting.system.clone();
    let degrees = begin("processor sensor", move || {
        sensors::processor_degrees(&system)
    });
    let system = setting.system.clone();
    let card = begin("card", move || sensors::card(&system));
    let programs = asked.programs.then(|| {
        let (place, pc) = (place.clone(), pc.clone());
        begin("programs", move || uses(&place, &*pc))
    });
    let disks: Vec<_> = setting
        .disks
        .iter()
        .map(|(name, folder)| {
            let (disk, folder) = (name.clone(), folder.clone());
            let (mounts, pc) = (setting.mounts.clone(), pc.clone());
            begin(format!("disk {}", folder.display()), move || {
                Disk::read(disk, &folder, &mounts, &pc)
            })
        })
        .collect();

    let whole = whole.by(until);
    let mut found: Vec<Disk> = Vec::new();
    let mut places = Vec::new();
    for disk in disks {
        let Some(disk) = disk.by(until).flatten() else {
            continue;
        };
        places.extend(disk.point.clone().map(|point| (disk.name.clone(), point)));
        if !found.iter().any(|other| other.is_same(&disk)) {
            found.push(disk);
        }
    }
    let figures = Figures {
        threads,
        busy: after.and_then(|after| after.busy(before?)),
        degrees: degrees.by(until).flatten(),
        card: card.by(until).flatten(),
        is_swamped: whole.as_ref().is_some_and(|whole| whole.is_swamped),
        memory: whole
            .as_ref()
            .map_or_else(Memory::default, |whole| whole.memory),
        up: whole.as_ref().and_then(|whole| whole.up),
        model: whole.map(|whole| whole.model).unwrap_or_default(),
        programs: programs
            .and_then(|programs| programs.by(until))
            .unwrap_or_else(Vec::<Use>::new),
        disks: found,
        places,
        drives: drives.by(until).unwrap_or(Err(Unknown::Late)),
    };
    report(asked, &figures, setting.unit)
}
