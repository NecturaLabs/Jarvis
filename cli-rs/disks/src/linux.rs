//! Linux: what UDisks knows. It reads each drive's own figures by itself, every ten minutes, and any user may
//! ask for them on the system bus.
//!
//! `busctl` of systemd asks it. Only what UDisks holds already is asked for: a call that reads a drive anew,
//! switches something or tests it is never made, and a UDisks that is not running is not started.
//!
//! Where UDisks keeps a drive holds its serial number. That is used in the next question and goes nowhere
//! else: no type here that holds it can be printed, and what `busctl` says of an error is not read.

use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsString,
    fs,
    io::Read as _,
    os::unix::ffi::OsStringExt as _,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use serde::{Deserialize, de::DeserializeOwned, de::IgnoredAny};
use serde_json::Value;

use crate::{Critical, Drive, Flaws, Health, Silent, Spare, Unknown, plain};

/// More than what UDisks tells of hundreds of drives.
const LARGEST: u64 = 16 << 20;
/// How many drives are asked for at once.
const ASKED_TOGETHER: usize = 8;
/// Bytes of what drives count in.
const SECTOR: u64 = 512;

/// Where and when it is asked. A test has its own.
pub struct Source {
    pub busctl: PathBuf,
    /// Linux's own list of block devices, which says what lies on what.
    pub blocks: PathBuf,
    pub now: SystemTime,
}

impl Default for Source {
    fn default() -> Self {
        Self {
            busctl: "busctl".into(),
            blocks: "/sys/class/block".into(),
            now: SystemTime::now(),
        }
    }
}

/// The first and only value of an answer.
#[derive(Deserialize)]
struct Reply<T> {
    data: (T,),
}

/// A value with its type beside it, which is known here.
#[derive(Deserialize)]
struct Of<T> {
    data: T,
}

#[derive(Deserialize)]
struct Object {
    #[serde(rename = "org.freedesktop.UDisks2.Drive")]
    drive: Option<Kept>,
    #[serde(rename = "org.freedesktop.UDisks2.Drive.Ata")]
    ata: Option<Ata>,
    #[serde(rename = "org.freedesktop.UDisks2.NVMe.Controller")]
    nvme: Option<Nvme>,
    #[serde(rename = "org.freedesktop.UDisks2.Block")]
    block: Option<Block>,
    #[serde(rename = "org.freedesktop.UDisks2.Filesystem")]
    files: Option<Files>,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct Kept {
    model: Of<String>,
    size: Of<u64>,
    optical: Of<bool>,
    media_available: Of<bool>,
    sort_key: Of<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct Ata {
    smart_supported: Of<bool>,
    smart_enabled: Of<bool>,
    /// Seconds since 1970. 0: never, and then the rest means nothing.
    smart_updated: Of<u64>,
    smart_failing: Of<bool>,
    /// 0: not known.
    smart_power_on_seconds: Of<u64>,
    /// Kelvin. 0: not known.
    smart_temperature: Of<f64>,
    /// Those at their maker's limit now. -1: not known.
    smart_num_attributes_failing: Of<i32>,
    /// Those it replaced and those it waits to replace. -1: not known.
    smart_num_bad_sectors: Of<i64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct Nvme {
    smart_updated: Of<u64>,
    smart_critical_warning: Of<Vec<String>>,
    smart_power_on_hours: Of<u64>,
    smart_temperature: Of<u16>,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct Block {
    device: Of<Vec<u8>>,
    drive: Of<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct Files {
    mount_points: Of<Vec<Vec<u8>>>,
}

/// Its number, name, flags, value, worst value and threshold, then the count as UDisks reads it with its unit.
type Attribute = (u8, String, u16, i64, i64, i64, i64, i64, IgnoredAny);

impl Source {
    /// As [`crate::read`].
    ///
    /// # Errors
    ///
    /// As there.
    pub fn read(&self, time: Duration) -> Result<Vec<Drive>, Unknown> {
        const ALL: [&str; 3] = [
            "/org/freedesktop/UDisks2",
            "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects",
        ];
        let until = Instant::now() + time;
        let objects: BTreeMap<String, Object> = self.ask(&ALL, until)?;
        let mut folders = self.folders(&objects);
        let mut drives: Vec<(&String, &Object, &Kept)> = objects
            .iter()
            .filter_map(|(at, object)| Some((at, object, object.drive.as_ref()?)))
            .filter(|(_, object, kept)| {
                // A disc drive and a card reader without a card are no drives that wear. NVMe need not say how
                // large it is.
                let is_there = kept.media_available.data && kept.size.data > 0;
                let nvme = object.nvme.as_ref();
                let tells = nvme.is_some_and(|nvme| nvme.smart_updated.data > 0);
                !kept.optical.data && (is_there || tells)
            })
            .collect();
        drives.sort_by_key(|(_, _, kept)| &kept.sort_key.data);
        let mut found = Vec::with_capacity(drives.len());
        for some in drives.chunks(ASKED_TOGETHER) {
            let healths: Vec<Result<Health, Silent>> = thread::scope(|scope| {
                let asked: Vec<_> = some
                    .iter()
                    .map(|(at, object, kept)| {
                        scope.spawn(move || self.health(at, object, kept, until))
                    })
                    .collect();
                let done = asked
                    .into_iter()
                    .map(|one| one.join().unwrap_or(Err(Silent::SoFar)));
                done.collect()
            });
            for ((at, _, kept), health) in some.iter().zip(healths) {
                found.push(Drive {
                    model: plain(&kept.model.data),
                    bytes: kept.size.data,
                    folders: folders
                        .remove(at.as_str())
                        .unwrap_or_default()
                        .into_iter()
                        .collect(),
                    health,
                });
            }
        }
        Ok(found)
    }

    fn health(
        &self,
        at: &str,
        object: &Object,
        kept: &Kept,
        until: Instant,
    ) -> Result<Health, Silent> {
        const GET: &str = "SmartGetAttributes";
        if let Some(nvme) = &object.nvme {
            const OF: &str = "org.freedesktop.UDisks2.NVMe.Controller";
            let age = self.age(nvme.smart_updated.data)?;
            let figures = self.ask(&[at, OF, GET, "a{sv}", "0"], until);
            Ok(Health {
                age,
                ..nvme.health(figures.ok().as_ref())
            })
        } else if let Some(ata) = &object.ata {
            const OF: &str = "org.freedesktop.UDisks2.Drive.Ata";
            if !ata.smart_supported.data || !ata.smart_enabled.data {
                return Err(Silent::Always);
            }
            let age = self.age(ata.smart_updated.data)?;
            let figures: Result<Vec<Attribute>, _> = self.ask(&[at, OF, GET, "a{sv}", "0"], until);
            Ok(Health {
                age,
                ..ata.health(kept, figures.ok().as_deref())
            })
        } else {
            Err(Silent::Always)
        }
    }

    /// How long ago UDisks asked a drive, from the seconds since 1970. 0: never.
    fn age(&self, updated: u64) -> Result<Duration, Silent> {
        if updated == 0 {
            return Err(Silent::SoFar);
        }
        let now = self.now.duration_since(UNIX_EPOCH).unwrap_or_default();
        Ok(now.saturating_sub(Duration::from_secs(updated)))
    }

    /// Where the file systems of each drive are mounted, also those that lie on it by way of encryption, a
    /// volume group or a RAID.
    fn folders<'a>(
        &self,
        objects: &'a BTreeMap<String, Object>,
    ) -> BTreeMap<&'a str, BTreeSet<PathBuf>> {
        let blocks = || {
            let blocks = objects.values().filter_map(|object| {
                let block = object.block.as_ref()?;
                Some((device(&block.device.data)?, block, object))
            });
            blocks.collect::<Vec<_>>()
        };
        let drives: BTreeMap<OsString, &str> = blocks()
            .into_iter()
            .filter(|(_, block, _)| block.drive.data != "/")
            .map(|(name, block, _)| (name, block.drive.data.as_str()))
            .collect();
        let mut found: BTreeMap<&str, BTreeSet<PathBuf>> = BTreeMap::new();
        for (name, _, object) in blocks() {
            let points = object.files.as_ref().map(|files| &files.mount_points.data);
            let points: Vec<PathBuf> = points.into_iter().flatten().map(|at| path(at)).collect();
            if points.is_empty() {
                continue;
            }
            let (mut next, mut seen) = (vec![name], BTreeSet::new());
            while let Some(name) = next.pop() {
                if let Some(drive) = drives.get(&name) {
                    found
                        .entry(drive)
                        .or_default()
                        .extend(points.iter().cloned());
                } else if let Ok(below) = fs::read_dir(self.blocks.join(&name).join("slaves"))
                    && seen.insert(name)
                {
                    next.extend(below.flatten().map(|one| one.file_name()));
                }
            }
        }
        found
    }

    fn ask<T: DeserializeOwned>(&self, call: &[&str], until: Instant) -> Result<T, Unknown> {
        const HOW: [&str; 6] = [
            "--system",
            "--json=short",
            "--auto-start=no",
            "--allow-interactive-authorization=no",
            "call",
            "org.freedesktop.UDisks2",
        ];
        let said = run(&self.busctl, &[&HOW[..], call].concat(), until)?;
        let reply: Reply<T> = serde_json::from_slice(&said).map_err(|_| Unknown::NoAnswer)?;
        Ok(reply.data.0)
    }
}

impl Nvme {
    fn health(&self, figures: Option<&BTreeMap<String, Of<Value>>>) -> Health {
        let figure = |name| figures?.get(name)?.data.as_u64();
        let percent = |name| figure(name).and_then(|figure| u32::try_from(figure).ok());
        let critical = self.smart_critical_warning.data.iter();
        Health {
            // It says why it warns instead.
            fails: false,
            at_limit: 0,
            critical: critical
                .map(|warning| match warning.as_str() {
                    "spare" => Critical::Spare,
                    "temperature" => Critical::Temperature,
                    "degraded" => Critical::Unreliable,
                    "readonly" => Critical::ReadOnly,
                    "volatile_mem" => Critical::Backup,
                    "pmr_readonly" => Critical::LastingMemory,
                    _ => Critical::Other,
                })
                .collect(),
            life_used: percent("percent_used"),
            // A virtual drive leaves both at 0.
            spare: percent("avail_spare")
                .zip(percent("spare_thresh"))
                .filter(|both| *both != (0, 0))
                .map(|(left, least)| Spare { left, least }),
            flaws: figure("media_errors").map(Flaws::MediaErrors),
            celsius: celsius(self.smart_temperature.data.into()),
            hours: Some(self.smart_power_on_hours.data).filter(|hours| *hours > 0),
            written: figure("total_data_written"),
            lacks_figures: figures.is_none(),
            age: Duration::ZERO,
        }
    }
}

impl Ata {
    fn health(&self, kept: &Kept, figures: Option<&[Attribute]>) -> Health {
        let known = Known::of(&kept.model.data);
        let figures = figures.map(|all| Figures { all, known });
        Health {
            fails: self.smart_failing.data,
            critical: Vec::new(),
            at_limit: u32::try_from(self.smart_num_attributes_failing.data).unwrap_or(0),
            life_used: figures.as_ref().and_then(Figures::life_used),
            spare: None, // no attribute for it means the same on every drive
            // Some makers count something else in the same figure, which is then far too large.
            flaws: u64::try_from(self.smart_num_bad_sectors.data)
                .ok()
                .filter(|count| *count <= kept.size.data / SECTOR)
                .map(Flaws::BadSectors),
            celsius: celsius(self.smart_temperature.data),
            hours: Some(self.smart_power_on_seconds.data / 3600).filter(|hours| *hours > 0),
            written: figures.as_ref().and_then(|one| one.written(kept.size.data)),
            lacks_figures: figures.is_none(),
            age: Duration::ZERO,
        }
    }
}

/// Drives whose attributes for wear are known, from the drive database of smartmontools. Each maker gives the
/// same number another meaning.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Known {
    Samsung,
    /// Crucial's own from the M500 on. The ones before count the other way round.
    Crucial,
    Other,
}

impl Known {
    fn of(model: &str) -> Self {
        let model = model.to_ascii_lowercase();
        let after = |start: &str| model.strip_prefix(start);
        let crucial = after("crucial_ct").or_else(|| after("ct"));
        let is_crucial =
            |rest: &str| rest.starts_with(|c: char| c.is_ascii_digit()) && rest.contains("ssd");
        if ["samsung ssd ", "samsung mz", "mz7"]
            .iter()
            .any(|start| model.starts_with(start))
        {
            Self::Samsung
        } else if crucial.is_some_and(is_crucial) {
            Self::Crucial
        } else {
            Self::Other
        }
    }
}

struct Figures<'a> {
    all: &'a [Attribute],
    known: Known,
}

impl Figures<'_> {
    const WEAR: u8 = 177; // of Samsung

    fn find(&self, id: u8) -> Option<&Attribute> {
        self.all.iter().find(|attribute| attribute.0 == id)
    }

    /// From the values that begin at 100 and say how much of its life is left.
    fn life_used(&self) -> Option<u32> {
        let left = match self.known {
            Known::Samsung => self.find(Self::WEAR),
            Known::Crucial => self.find(202),
            // UDisks gives this name only to Intel's drives that have it.
            Known::Other => self
                .all
                .iter()
                .find(|one| one.1 == "media-wearout-indicator"),
        };
        let left = u32::try_from(left?.3).ok()?;
        100_u32.checked_sub(left)
    }

    /// Only Samsung's: others count in units of their own.
    fn written(&self, size: u64) -> Option<u64> {
        const MEGABYTES: i64 = 7;
        const PLAIN: i64 = 1;
        let (written, wear) = (self.find(241)?, self.find(Self::WEAR)?);
        if self.known != Known::Samsung {
            return None;
        }
        let count = u128::try_from(written.6).ok()?;
        let sectors = match written.7 {
            // UDisks takes a sector for 32 MiB and gives the megabytes of that.
            MEGABYTES => (count * 1_000_000).div_ceil(u128::from(SECTOR) << 16),
            PLAIN => count,
            _ => return None,
        };
        // It counts them in 64 bits of such bytes, so from 281 TB on it begins again at 0. How often each block
        // was written, on average, says whether that may have been.
        const AGAIN: u128 = 1 << 48;
        let times = u128::try_from(wear.6).ok().filter(|_| wear.7 == PLAIN)?;
        if times * u128::from(size) >= AGAIN {
            return None;
        }
        u64::try_from(sectors * u128::from(SECTOR)).ok()
    }
}

fn celsius(kelvin: f64) -> Option<f64> {
    (kelvin > 0.0).then_some(kelvin - 273.15)
}

/// `/dev/sda1` as Linux lists it: `sda1`.
fn device(path: &[u8]) -> Option<OsString> {
    self::path(path).file_name().map(OsString::from)
}

/// A path as UDisks gives it, with a zero at its end.
fn path(bytes: &[u8]) -> PathBuf {
    let bytes = bytes.strip_suffix(&[0]).unwrap_or(bytes);
    OsString::from_vec(bytes.to_vec()).into()
}

/// What a program writes, once it went well. It is ended when it is late.
fn run(program: &Path, args: &[&str], until: Instant) -> Result<Vec<u8>, Unknown> {
    const PAUSE: Duration = Duration::from_millis(2);
    let left = || until.saturating_duration_since(Instant::now());
    if left().is_zero() {
        return Err(Unknown::Late);
    }
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| Unknown::NoAnswer)?;
    let (send, done) = mpsc::channel();
    if let Some(output) = child.stdout.take() {
        let read = move || {
            let mut said = Vec::new();
            let read = output.take(LARGEST).read_to_end(&mut said);
            let _ = send.send(read.map(|_| said));
        };
        // Without one there is nobody to send, which is no answer.
        drop(thread::Builder::new().spawn(read));
    }
    let said = done.recv_timeout(left());
    let status = loop {
        match child.try_wait() {
            Ok(None) if said.is_ok() && !left().is_zero() => thread::sleep(PAUSE),
            Ok(status) => break status,
            Err(_) => break None,
        }
    };
    if status.is_none() {
        let _ = child.kill();
        let _ = child.wait();
    }
    match (said, status) {
        (Ok(Ok(said)), Some(status)) if status.success() => Ok(said),
        (Err(mpsc::RecvTimeoutError::Timeout), _) | (Ok(Ok(_)), None) => Err(Unknown::Late),
        _ => Err(Unknown::NoAnswer),
    }
}
