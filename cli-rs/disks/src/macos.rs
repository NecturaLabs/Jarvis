//! macOS: what `diskutil` tells any user, which comes with the system. An internal drive gives its health log
//! there; of another one macOS says at most whether it fails, and of most behind USB nothing.
//!
//! `diskutil` changes nothing with the two commands that are used: `list` and `info`.

use std::{
    collections::{BTreeMap, BTreeSet},
    path::PathBuf,
};
#[cfg(target_os = "macos")]
use std::{
    path::Path,
    thread,
    time::{Duration, Instant},
};

use crate::{Drive, Flaws, Health, Missing, Silent, Spare, health::celsius, nvme, plain};
#[cfg(target_os = "macos")]
use crate::{Unknown, run::run};

/// As [`crate::read`].
///
/// # Errors
///
/// As there.
#[cfg(target_os = "macos")]
pub fn read(time: Duration) -> Result<Vec<Drive>, Unknown> {
    /// How many drives are asked for at once.
    const ASKED_TOGETHER: usize = 8;
    let until = Instant::now() + time;
    let ask = |args: &[&str]| -> Result<Value, Unknown> {
        let said = run(Path::new("/usr/sbin/diskutil"), args, until)?;
        let said = String::from_utf8(said).map_err(|_| Unknown::NoAnswer)?;
        parse(&said).ok_or(Unknown::NoAnswer)
    };
    let list = ask(&["list", "-plist"])?;
    let mut folders = folders(&list);
    let names = drives(&list);
    let mut found = Vec::new();
    for some in names.chunks(ASKED_TOGETHER) {
        let told: Vec<_> = thread::scope(|scope| {
            let ask = &ask;
            let asked: Vec<_> = some
                .iter()
                .map(|name| scope.spawn(move || ask(&["info", "-plist", name])))
                .collect();
            let done = asked
                .into_iter()
                .map(|one| one.join().unwrap_or(Err(Unknown::NoAnswer)));
            done.collect()
        });
        for (name, told) in some.iter().zip(told) {
            let folders = folders
                .remove(name)
                .unwrap_or_default()
                .into_iter()
                .collect();
            found.extend(drive(told.as_ref().ok(), folders));
        }
    }
    Ok(found)
}

/// What a property list holds, as far as it is used here.
#[derive(Clone, Debug, PartialEq)]
enum Value {
    Text(String),
    Number(u64),
    List(Vec<Value>),
    Fields(BTreeMap<String, Value>),
    /// Another kind, or a number below 0.
    Other,
}

impl Value {
    fn get(&self, name: &str) -> &Value {
        match self {
            Self::Fields(fields) => fields.get(name).unwrap_or(&Self::Other),
            _ => &Self::Other,
        }
    }

    fn text(&self) -> Option<&str> {
        match self {
            Self::Text(text) => Some(text),
            _ => None,
        }
    }

    fn number(&self) -> Option<u64> {
        match self {
            Self::Number(number) => Some(*number),
            _ => None,
        }
    }

    fn list(&self) -> &[Value] {
        match self {
            Self::List(list) => list,
            _ => &[],
        }
    }
}

fn parse(text: &str) -> Option<Value> {
    let options = roxmltree::ParsingOptions {
        allow_dtd: true, // each list names its kind in one
        ..Default::default()
    };
    let document = roxmltree::Document::parse_with_options(text, options).ok()?;
    Some(value(document.root_element().first_element_child()?))
}

fn value(node: roxmltree::Node<'_, '_>) -> Value {
    let below = || node.children().filter(roxmltree::Node::is_element);
    let text = || node.text().unwrap_or_default();
    match node.tag_name().name() {
        "string" => Value::Text(text().to_owned()),
        "integer" => text().trim().parse().map_or(Value::Other, Value::Number),
        "array" => Value::List(below().map(value).collect()),
        "dict" => {
            let all: Vec<_> = below().collect();
            let (pairs, _) = all.as_chunks();
            let field = |[name, inside]: &[roxmltree::Node<'_, '_>; 2]| {
                (name.text().unwrap_or_default().to_owned(), value(*inside))
            };
            Value::Fields(pairs.iter().map(field).collect())
        }
        _ => Value::Other,
    }
}

const PARTS: &str = "AllDisksAndPartitions";
/// On which partitions a disk lies that APFS makes up.
const STORES: &str = "APFSPhysicalStores";
const NAME: &str = "DeviceIdentifier";

/// The drives of `diskutil list`, and not the disks that APFS makes up on them.
fn drives(list: &Value) -> Vec<String> {
    let disks = list.get(PARTS).list().iter();
    let real = disks.filter(|disk| disk.get(STORES).list().is_empty());
    real.filter_map(|disk| Some(disk.get(NAME).text()?.to_owned()))
        .collect()
}

/// Where the volumes of each drive are mounted.
fn folders(list: &Value) -> BTreeMap<String, BTreeSet<PathBuf>> {
    let mut found: BTreeMap<String, BTreeSet<PathBuf>> = BTreeMap::new();
    for disk in list.get(PARTS).list() {
        let own = disk.get(NAME).text().into_iter();
        let stores = disk.get(STORES).list().iter();
        let stores: Vec<_> = stores.filter_map(|store| store.get(NAME).text()).collect();
        let on: Vec<_> = if stores.is_empty() {
            own.collect()
        } else {
            stores
        };
        let parts = ["Partitions", "APFSVolumes"]
            .into_iter()
            .flat_map(|kind| disk.get(kind).list());
        for part in parts.chain([disk]) {
            // The system itself runs from a snapshot of its volume.
            let snapshots = part.get("MountedSnapshots").list().iter();
            let snapshots = snapshots.map(|one| one.get("SnapshotMountPoint"));
            for point in snapshots
                .chain([part.get("MountPoint")])
                .filter_map(Value::text)
            {
                for name in on.iter().filter(|_| !point.is_empty()) {
                    found
                        .entry(whole(name).to_owned())
                        .or_default()
                        .insert(point.into());
                }
            }
        }
    }
    found
}

/// The drive that a partition is on: `disk0` for `disk0s2`.
fn whole(name: &str) -> &str {
    let number = name.strip_prefix("disk").unwrap_or_default();
    let digits = number.bytes().take_while(u8::is_ascii_digit).count();
    &name[..name.len() - number.len() + digits]
}

/// A drive of `diskutil info`, which may have given no answer. Nothing for a file that is shown as one.
fn drive(told: Option<&Value>, folders: Vec<PathBuf>) -> Option<Drive> {
    let Some(told) = told else {
        // It is there, and that is all that is known.
        return Some(Drive {
            model: String::new(),
            bytes: 0,
            folders,
            health: Err(Silent::Late),
        });
    };
    if told.get("VirtualOrPhysical").text() == Some("Virtual") {
        return None;
    }
    let bytes = ["Size", "TotalSize"]
        .into_iter()
        .find_map(|name| told.get(name).number());
    Some(Drive {
        model: plain(told.get("MediaName").text().unwrap_or_default()),
        bytes: bytes.unwrap_or(0),
        folders,
        health: health(told),
    })
}

fn health(told: &Value) -> Result<Health, Silent> {
    let fails = match told.get("SMARTStatus").text() {
        Some("Verified") => false,
        Some("Failing") => true,
        _ => return Err(Silent::Always), // "Not Supported"
    };
    let log = told.get("SMARTDeviceSpecificKeysMayVaryNotGuaranteed");
    let percent = |name| {
        log.get(name)
            .number()
            .and_then(|number| u32::try_from(number).ok())
    };
    // In two halves. No drive comes near what the lower one holds.
    let large = |name: &str| match log.get(&format!("{name}_1")).number() {
        None | Some(0) => log.get(&format!("{name}_0")).number(),
        Some(_) => Some(u64::MAX),
    };
    let life_used = percent("PERCENTAGE_USED");
    let flaws = large("MEDIA_ERRORS").map(Flaws::MediaErrors);
    let is_whole = life_used.is_some() && flaws.is_some();
    Ok(Health {
        fails,
        critical: Vec::new(), // it does not tell why
        life_used,
        spare: percent("AVAILABLE_SPARE")
            .zip(percent("AVAILABLE_SPARE_THRESHOLD"))
            .and_then(|(left, least)| Spare::told(left, least)),
        flaws,
        celsius: percent("TEMPERATURE").and_then(|kelvin| celsius(kelvin.into())),
        hours: large("POWER_ON_HOURS").filter(|hours| *hours > 0),
        written: large("DATA_UNITS_WRITTEN").map(|units| units.saturating_mul(nvme::UNIT)),
        missing: (!is_whole).then_some(Missing::Untold),
        ..Health::default()
    })
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use super::*;

    const HEAD: &str = "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE plist PUBLIC \
        \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n<plist version=\"1.0\">\n";

    fn list(inside: &str) -> Value {
        parse(&format!("{HEAD}{inside}\n</plist>\n")).unwrap()
    }

    const LIST: &str = "<dict>
      <key>AllDisks</key><array><string>disk0</string><string>disk3s1s1</string></array>
      <key>AllDisksAndPartitions</key>
      <array>
        <dict>
          <key>Content</key><string>GUID_partition_scheme</string>
          <key>DeviceIdentifier</key><string>disk0</string>
          <key>OSInternal</key><false/>
          <key>Partitions</key>
          <array>
            <dict><key>DeviceIdentifier</key><string>disk0s1</string><key>Size</key><integer>524288000</integer></dict>
            <dict><key>DeviceIdentifier</key><string>disk0s2</string><key>Size</key><integer>494384795648</integer></dict>
          </array>
        </dict>
        <dict>
          <key>APFSPhysicalStores</key>
          <array><dict><key>DeviceIdentifier</key><string>disk0s2</string></dict></array>
          <key>APFSVolumes</key>
          <array>
            <dict>
              <key>DeviceIdentifier</key><string>disk3s1</string>
              <key>MountedSnapshots</key>
              <array><dict><key>SnapshotMountPoint</key><string>/</string></dict></array>
            </dict>
            <dict>
              <key>DeviceIdentifier</key><string>disk3s5</string>
              <key>MountPoint</key><string>/System/Volumes/Data</string>
            </dict>
          </array>
          <key>DeviceIdentifier</key><string>disk3</string>
          <key>Partitions</key><array/>
        </dict>
        <dict>
          <key>DeviceIdentifier</key><string>disk12</string>
          <key>Partitions</key>
          <array>
            <dict><key>DeviceIdentifier</key><string>disk12s1</string>
              <key>MountPoint</key><string>/Volumes/My &amp; yours</string></dict>
          </array>
        </dict>
      </array>
    </dict>";

    #[test]
    fn the_drives_are_told_from_what_apfs_makes_up_on_them() {
        let list = list(LIST);
        assert_eq!(drives(&list), ["disk0", "disk12"]);
        let folders = folders(&list);
        let on = |name: &str| {
            folders[name]
                .iter()
                .map(|at| at.to_str().unwrap())
                .collect::<Vec<_>>()
        };
        assert_eq!(on("disk0"), ["/", "/System/Volumes/Data"]);
        assert_eq!(on("disk12"), ["/Volumes/My & yours"]);
        assert_eq!(folders.len(), 2);
        assert_eq!((whole("disk0s2s1"), whole("disk12")), ("disk0", "disk12"));
    }

    fn info(status: &str, more: &str) -> Value {
        list(&format!(
            "<dict><key>MediaName</key><string>ORBIT SSD M1</string><key>Size</key><integer>500277792768</integer>
            <key>SMARTStatus</key><string>{status}</string><key>SolidState</key><true/>{more}</dict>"
        ))
    }

    #[test]
    fn an_internal_drive_tells_its_health_log() {
        let log = "<key>VirtualOrPhysical</key><string>Physical</string>
            <key>SMARTDeviceSpecificKeysMayVaryNotGuaranteed</key><dict>
            <key>AVAILABLE_SPARE</key><integer>100</integer>
            <key>AVAILABLE_SPARE_THRESHOLD</key><integer>99</integer>
            <key>DATA_UNITS_WRITTEN_0</key><integer>20000000</integer>
            <key>DATA_UNITS_WRITTEN_1</key><integer>0</integer>
            <key>MEDIA_ERRORS_0</key><integer>0</integer><key>MEDIA_ERRORS_1</key><integer>0</integer>
            <key>PERCENTAGE_USED</key><integer>3</integer>
            <key>POWER_ON_HOURS_0</key><integer>5000</integer>
            <key>TEMPERATURE</key><integer>310</integer></dict>";
        let read = drive(Some(&info("Verified", log)), vec!["/".into()]).unwrap();
        let expected = Health {
            life_used: Some(3),
            spare: Some(Spare {
                left: 100,
                least: 99,
            }),
            flaws: Some(Flaws::MediaErrors(0)),
            celsius: Some(310.0 - 273.15),
            hours: Some(5000),
            written: Some(10_240_000_000_000),
            ..Health::default()
        };
        assert_eq!(
            (read.model.as_str(), read.bytes),
            ("ORBIT SSD M1", 500_277_792_768)
        );
        assert_eq!(read.health, Ok(expected));

        // One that does not tell of its errors is not taken for whole.
        let log = log.replace("MEDIA_ERRORS", "OTHER_ERRORS");
        let health = drive(Some(&info("Verified", &log)), Vec::new())
            .unwrap()
            .health
            .unwrap();
        assert_eq!(
            (health.life_used, health.missing),
            (Some(3), Some(Missing::Untold))
        );
    }

    #[test]
    fn another_drive_says_at_most_whether_it_fails() {
        let empty = "<key>SMARTDeviceSpecificKeysMayVaryNotGuaranteed</key><dict/>";
        for (status, fails) in [("Verified", false), ("Failing", true)] {
            let health = drive(Some(&info(status, empty)), Vec::new())
                .unwrap()
                .health
                .unwrap();
            assert_eq!(
                (health.fails, health.missing),
                (fails, Some(Missing::Untold))
            );
            assert_eq!(health.life_used, None);
        }
        let of =
            |told: Option<&Value>| drive(told, Vec::new()).map(|drive| (drive.bytes, drive.health));
        let silent = |bytes, why| Some((bytes, Err(why)));
        assert_eq!(
            of(Some(&info("Not Supported", empty))),
            silent(500_277_792_768, Silent::Always)
        );
        assert_eq!(of(Some(&list("<dict/>"))), silent(0, Silent::Always));
        assert_eq!(of(None), silent(0, Silent::Late));
        let image = "<key>VirtualOrPhysical</key><string>Virtual</string>";
        assert_eq!(of(Some(&info("Not Supported", image))), None);
        assert_eq!(parse("no list"), None);
    }
}
