//! What is read of UDisks, on made-up drives. `tests/busctl.sh` stands in for the bus.

#![cfg(target_os = "linux")]
#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs,
    os::unix::fs::symlink,
    path::{Path, PathBuf},
    time::{Duration, Instant, UNIX_EPOCH},
};

use jarvis_disks::{
    Critical, Drive, Flaws, Health, Silent, Spare, Unknown, Warning, linux::Source,
};
use serde_json::{Map, Value, json};

const LONG: Duration = Duration::from_secs(20);
/// What must stay where UDisks keeps it.
const SERIAL: &str = "MADEUPSERIAL";
/// Seconds since 1970.
const NOW: u64 = 1_798_000_000;

struct Bus {
    folder: PathBuf,
    objects: Map<String, Value>,
}

impl Bus {
    fn new(name: &str) -> Self {
        let name = format!("jarvis-disks-{}-{name}", std::process::id());
        let folder = std::env::temp_dir().join(name);
        fs::create_dir(&folder).unwrap();
        let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/busctl.sh");
        symlink(script, folder.join("busctl")).unwrap();
        Self {
            folder,
            objects: Map::new(),
        }
    }

    /// Adds a drive, with what it says of itself.
    fn drive(&mut self, name: &str, model: &str, health: Option<(&str, Value)>) {
        let mut object = json!({"org.freedesktop.UDisks2.Drive": {
            "Model": of(model), "Serial": of(SERIAL), "WWN": of(SERIAL), "Id": of(SERIAL),
            "Size": of(1_024_209_543_168_u64), "Optical": of(false), "MediaAvailable": of(true),
            "SortKey": of(name), "RotationRate": of(0),
        }});
        if let Some((kind, health)) = health {
            object[format!("org.freedesktop.UDisks2.{kind}")] = health;
        }
        self.objects.insert(at(name), object);
    }

    /// Adds a block device, on a drive or on others.
    fn block(&mut self, name: &str, drive: Option<&str>, below: &[&str], points: &[&str]) {
        let bytes = |text: &str| [text.as_bytes(), &[0]].concat();
        let mut object = json!({"org.freedesktop.UDisks2.Block": {
            "Device": of(bytes(&format!("/dev/{name}"))),
            "Drive": of(drive.map_or("/".into(), at)),
        }});
        if !points.is_empty() {
            let points: Vec<_> = points.iter().map(|point| bytes(point)).collect();
            object["org.freedesktop.UDisks2.Filesystem"] = json!({"MountPoints": of(points)});
        }
        self.objects.insert(
            format!("/org/freedesktop/UDisks2/block_devices/{name}"),
            object,
        );
        for one in below {
            fs::create_dir_all(self.folder.join(format!("block/{name}/slaves/{one}"))).unwrap();
        }
    }

    fn figures(&self, name: &str, figures: &Value) {
        self.write(
            &format!("{name}_{SERIAL}.json"),
            &json!({"type": "", "data": [figures]}),
        );
    }

    fn write(&self, file: &str, what: &Value) {
        fs::write(self.folder.join(file), what.to_string()).unwrap();
    }

    fn hang(&self, file: &str) {
        fs::write(self.folder.join(file), "").unwrap();
    }

    fn read(&self, time: Duration) -> Result<Vec<Drive>, Unknown> {
        self.write("UDisks2.json", &json!({"type": "", "data": [self.objects]}));
        self.ask(time)
    }

    fn ask(&self, time: Duration) -> Result<Vec<Drive>, Unknown> {
        let source = Source {
            busctl: self.folder.join("busctl"),
            blocks: self.folder.join("block"),
            now: UNIX_EPOCH + Duration::from_secs(NOW),
        };
        source.read(time)
    }
}

impl Drop for Bus {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.folder);
    }
}

fn at(name: &str) -> String {
    format!("/org/freedesktop/UDisks2/drives/{name}_{SERIAL}")
}

fn of(data: impl serde::Serialize) -> Value {
    json!({"type": "?", "data": data})
}

fn nvme(updated: u64, critical: &[&str]) -> Option<(&'static str, Value)> {
    Some((
        "NVMe.Controller",
        json!({
            "SmartUpdated": of(updated), "SmartCriticalWarning": of(critical),
            "SmartPowerOnHours": of(1300), "SmartTemperature": of(323), "SubsystemNQN": of(SERIAL),
        }),
    ))
}

fn ata(changed: &Value) -> Option<(&'static str, Value)> {
    let mut says = json!({
        "SmartSupported": of(true), "SmartEnabled": of(true), "SmartUpdated": of(NOW),
        "SmartFailing": of(false), "SmartPowerOnSeconds": of(7_200), "SmartTemperature": of(307.15),
        "SmartNumBadSectors": of(0), "SmartNumAttributesFailing": of(0),
    });
    for (name, value) in changed.as_object().unwrap() {
        says[name] = of(value);
    }
    Some(("Drive.Ata", says))
}

/// An attribute with its value, and its count in a unit.
fn attribute(id: u8, name: &str, value: i64, count: i64, unit: i64) -> Value {
    json!([id, name, 50, value, value, 0, count, unit, {}])
}

fn healths(bus: &Bus) -> Vec<Health> {
    let drives = bus.read(LONG).unwrap().into_iter();
    drives.map(|drive| drive.health.unwrap()).collect()
}

#[test]
fn an_nvme_drive_tells_its_figures_and_where_it_is_used() {
    let mut bus = Bus::new("nvme");
    bus.drive(
        "nvme0",
        "Orbit SSD 1TB",
        nvme(NOW - 7200, &["readonly", "of tomorrow"]),
    );
    bus.figures(
        "nvme0",
        &json!({
            "avail_spare": of(9), "spare_thresh": of(10), "percent_used": of(104),
            "total_data_written": of(512_000_000_000_000_u64), "media_errors": of(2),
            "temp_sensors": of([323, 0]),
        }),
    );
    bus.block("nvme0n1", Some("nvme0"), &[], &[]);
    bus.block("nvme0n1p1", Some("nvme0"), &[], &["/boot"]);
    bus.block("nvme0n1p2", Some("nvme0"), &[], &[]);
    // Encrypted, and a volume of a group on that.
    bus.block("dm-0", None, &["nvme0n1p2"], &[]);
    bus.block("dm-1", None, &["dm-0"], &["/", "/home"]);
    bus.block("zram0", None, &[], &[]);

    let drives = bus.read(LONG).unwrap();

    let health = Health {
        fails: false,
        critical: vec![Critical::ReadOnly, Critical::Other],
        life_used: Some(104),
        spare: Some(Spare { left: 9, least: 10 }),
        flaws: Some(Flaws::MediaErrors(2)),
        celsius: Some(323.0 - 273.15),
        hours: Some(1300),
        written: Some(512_000_000_000_000),
        missing: None,
        at_limit: 0,
        age: Duration::from_hours(2),
    };
    let expected = Drive {
        model: "Orbit SSD 1TB".into(),
        bytes: 1_024_209_543_168,
        folders: ["/", "/boot", "/home"].map(PathBuf::from).into(),
        health: Ok(health),
    };
    assert_eq!(drives, [expected]);
    assert!(!format!("{drives:?}").contains(SERIAL));
}

#[test]
fn a_sata_drive_tells_what_its_maker_is_known_to_mean() {
    let mut bus = Bus::new("sata");
    let written = attribute(241, "total-lbas-written", 99, 1_677_721_600_100, 7);
    let wear = |times| attribute(177, "wear-leveling-count", 95, times, 1);
    let left = attribute(202, "ta-increase-count", 60, 40, 1);
    let indicator = attribute(233, "media-wearout-indicator", 88, 0, 6);
    for (name, model, figures) in [
        ("a", "Samsung SSD 860 PRO 512GB", json!([wear(20), written])),
        // So worn that the count may have begun again.
        (
            "b",
            "Samsung SSD 860 PRO 512GB",
            json!([wear(300), written]),
        ),
        ("c", "CT1000MX500SSD1", json!([left, written, wear(20)])),
        ("d", "INTEL SSDSC2CT240A3", json!([indicator])),
        ("e", "Unheard Of 1TB", json!([wear(20), written, left])),
    ] {
        bus.drive(name, model, ata(&json!({})));
        bus.figures(name, &figures);
    }

    let found = healths(&bus);

    let life: Vec<_> = found.iter().map(|health| health.life_used).collect();
    assert_eq!(life, [Some(5), Some(5), Some(40), Some(12), None]);
    let written: Vec<_> = found.iter().map(|health| health.written).collect();
    // 50,000,000,003 sectors.
    assert_eq!(written, [Some(25_600_000_001_536), None, None, None, None]);
    for health in found {
        assert_eq!(health.warnings(), []);
        assert_eq!((health.hours, health.spare), (Some(2), None));
        assert_eq!(health.flaws, Some(Flaws::BadSectors(0)));
        assert_eq!(health.celsius.map(f64::round), Some(34.0));
    }
}

#[test]
fn a_sata_drive_that_fails_says_so() {
    let mut bus = Bus::new("fails");
    let unknown = json!({"SmartNumBadSectors": -1, "SmartTemperature": 0.0, "SmartPowerOnSeconds": 0,
            "SmartNumAttributesFailing": -1});
    bus.drive(
        "a",
        "Orbit HD",
        ata(&json!({"SmartFailing": true, "SmartNumBadSectors": 12})),
    );
    bus.drive("b", "Orbit HD", ata(&unknown));
    // UDisks adds the raw counts, in which a maker may keep something else.
    let odd = json!({"SmartNumBadSectors": 1_i64 << 32, "SmartNumAttributesFailing": 1});
    bus.drive("c", "Orbit HD", ata(&odd));
    for name in ["a", "b", "c"] {
        bus.figures(name, &json!([]));
    }

    let found = healths(&bus);

    assert_eq!(found[2].warnings(), [Warning::AtLimit(1)]);
    assert_eq!(found[2].flaws, None);
    let expected = [Warning::Fails, Warning::Flaws(Flaws::BadSectors(12))];
    assert_eq!(found[0].warnings(), expected);
    assert_eq!(found[1], Health::default());
}

#[test]
fn a_drive_without_figures_of_its_own_tells_nothing() {
    let mut bus = Bus::new("silent");
    bus.drive("a", "Stick", None);
    bus.drive("b", "Never asked", nvme(0, &[]));
    bus.drive("c", "Switched off", ata(&json!({"SmartEnabled": false})));
    bus.drive("d", "Never asked", ata(&json!({"SmartUpdated": 0})));
    bus.drive("e", "No such thing", ata(&json!({"SmartSupported": false})));
    for (name, property, value) in [
        ("f", "Optical", json!(true)),
        ("g", "MediaAvailable", json!(false)),
        ("h", "Size", json!(0)),
    ] {
        bus.drive(name, "No drive that wears", None);
        let object = &mut bus.objects[&at(name)];
        object["org.freedesktop.UDisks2.Drive"][property] = of(value);
    }

    let drives = bus.read(LONG).unwrap();

    let healths: Vec<_> = drives.into_iter().map(|drive| drive.health).collect();
    let [always, so_far] = [Silent::Always, Silent::SoFar].map(Err);
    assert_eq!(
        healths,
        [
            always.clone(),
            so_far.clone(),
            always.clone(),
            so_far,
            always
        ]
    );
}

#[test]
fn an_nvme_drive_need_not_know_its_size_or_its_spare_blocks() {
    let mut bus = Bus::new("size");
    bus.drive("a", "Orbit SSD", nvme(NOW, &["degraded"]));
    let object = &mut bus.objects[&at("a")];
    object["org.freedesktop.UDisks2.Drive"]["Size"] = of(0);
    object["org.freedesktop.UDisks2.Drive"]["MediaAvailable"] = of(false);
    let figures = json!({"avail_spare": of(0), "spare_thresh": of(0), "percent_used": of(0)});
    bus.figures("a", &figures);

    let [drive] = &bus.read(LONG).unwrap()[..] else {
        panic!("one drive");
    };

    let health = drive.health.as_ref().unwrap();
    assert_eq!((drive.bytes, health.spare), (0, None));
    assert_eq!(health.warnings(), [Warning::Critical(Critical::Unreliable)]);
}

#[test]
fn only_what_udisks_holds_is_asked_for_and_nothing_is_started() {
    let mut bus = Bus::new("asked");
    bus.drive("a", "Orbit SSD", nvme(1, &[]));
    bus.drive("b", "Orbit HD", ata(&json!({})));
    bus.drive("c", "Stick", None);
    bus.read(LONG).unwrap();

    let asked = fs::read_to_string(bus.folder.join("asked")).unwrap();
    let mut calls: Vec<&str> = Vec::new();
    for line in asked.lines() {
        assert!(line.contains("--auto-start=no --allow-interactive-authorization=no call "));
        calls.extend(
            line.split(' ')
                .filter(|word| word.contains("Get") || word.contains("Smart")),
        );
    }
    calls.sort_unstable();
    assert_eq!(
        calls,
        [
            "GetManagedObjects",
            "SmartGetAttributes",
            "SmartGetAttributes"
        ]
    );
}

#[test]
fn a_drive_whose_figures_hang_is_told_of_without_them() {
    let mut bus = Bus::new("hangs");
    bus.drive("a", "Orbit SSD", nvme(1, &["degraded"]));
    bus.drive("b", "Orbit SSD", nvme(1, &[]));
    bus.drive("c", "Orbit SSD", nvme(1, &[]));
    bus.hang(&format!("a_{SERIAL}.hangs"));
    bus.figures("b", &json!({"percent_used": of(3)}));

    let begun = Instant::now();
    let drives = bus.read(Duration::from_secs(3)).unwrap();

    assert!(begun.elapsed() < LONG / 2);
    let healths: Vec<_> = drives
        .into_iter()
        .map(|drive| drive.health.unwrap())
        .collect();
    let lacks: Vec<_> = healths
        .iter()
        .map(|health| health.missing.is_some())
        .collect();
    assert_eq!(lacks, [true, false, true]); // the last one's failed
    assert_eq!(healths[0].critical, [Critical::Unreliable]);
    assert_eq!(healths[1].life_used, Some(3));
}

#[test]
fn a_bus_that_hangs_or_has_no_udisks_is_why_nothing_is_known() {
    let bus = Bus::new("late");
    assert_eq!(bus.ask(LONG), Err(Unknown::NoAnswer)); // the call fails
    fs::write(bus.folder.join("UDisks2.json"), "no JSON").unwrap();
    assert_eq!(bus.ask(LONG), Err(Unknown::NoAnswer));
    bus.hang("UDisks2.hangs");
    let begun = Instant::now();
    assert_eq!(bus.ask(Duration::from_millis(300)), Err(Unknown::Late));
    assert!(begun.elapsed() < LONG / 2);
    fs::remove_file(bus.folder.join("busctl")).unwrap();
    assert_eq!(bus.ask(LONG), Err(Unknown::NoAnswer));
}
