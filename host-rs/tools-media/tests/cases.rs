//! What is worked out about a video and the command lines that open one, as the cases of
//! `contracts/cases/media.json` say.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{fs, os::unix::fs::symlink, path::Path, time::Duration};

use jarvis_system::{folder::Private, scope::Ran};
use jarvis_tools_media::{
    Failed,
    video::{self, Facts, Probe, Sound},
    watch,
    ytdlp::{self, Kind},
};
use serde::de::DeserializeOwned;
use serde_json::{Map, Value};

const FOLDER: &str = "/work/a";

fn cases<T: DeserializeOwned>(about: &str) -> T {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases/media.json");
    let mut cases: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    serde_json::from_value(cases[about].take()).unwrap()
}

/// Where a system's /lib64 and /sbin lead.
struct System(&'static str, &'static str);

/// The one of the cases, which has all in one folder, and one with a folder for each.
const SYSTEMS: [System; 2] = [
    System("usr/lib", "usr/bin"),
    System("usr/lib64", "usr/sbin"),
];

impl System {
    fn links(&self) -> [(&str, &str); 4] {
        let Self(lib64, sbin) = self;
        [
            ("/bin", "usr/bin"),
            ("/lib", "usr/lib"),
            ("/lib64", lib64),
            ("/sbin", sbin),
        ]
    }

    fn lay(&self) -> Private {
        let place = Private::new(&std::env::temp_dir(), "jarvis-media-").unwrap();
        for (at, to) in self.links() {
            symlink(to, place.path().join(&at[1..])).unwrap();
        }
        place
    }

    /// The command of a case, with this system's links.
    fn has(&self, mut command: Vec<String>) -> Vec<String> {
        for (at, to) in self.links() {
            if let Some(place) = command.iter().position(|it| it == at) {
                command[place - 1] = to.into();
            }
        }
        command
    }
}

fn read<T: DeserializeOwned>(value: &Value) -> T {
    serde_json::from_value(value.clone()).unwrap()
}

/// Whether two moments are the same to a thousandth of a second, which is all FFmpeg is told.
fn close(a: f64, b: f64) -> bool {
    (a - b).abs() < 1e-9
}

#[test]
fn moments_are_written_as_the_cases_say() {
    for (seconds, clock) in cases::<Map<String, Value>>("clock") {
        assert_eq!(video::clock(seconds.parse().unwrap()), clock, "{seconds}");
    }
    for (seconds, name) in cases::<Map<String, Value>>("frame_names") {
        assert_eq!(
            video::frame_name(seconds.parse().unwrap()),
            name,
            "{seconds}"
        );
    }
}

#[test]
fn a_part_and_its_frames_are_chosen_as_the_cases_say() {
    for case in cases::<Vec<Value>>("windows") {
        let [start, end] = ["start", "end"].map(|key| read(&case[key]));
        match video::window(case["seconds"].as_f64().unwrap(), start, end) {
            Ok((start, end)) => {
                let (from, to): (f64, f64) = read(&case["gives"]);
                assert!(close(start, from) && close(end, to), "{case}");
            }
            Err(failed) => assert_eq!(failed, Failed::Said(read(&case["fails"]))),
        }
    }
    for case in cases::<Vec<Value>>("moments") {
        let found = video::moments(read(&case["part"]), read(&case["count"]));
        let gives: Vec<f64> = read(&case["gives"]);
        assert_eq!(found.len(), gives.len());
        assert!(
            found.iter().zip(&gives).all(|(a, b)| close(*a, *b)),
            "{case}"
        );
    }
}

#[test]
fn a_video_is_described_as_the_cases_say() {
    for case in cases::<Vec<Value>>("probes") {
        let found = video::probe(case["said"].as_str().unwrap());
        let gives: Option<(f64, bool, bool)> = case.get("gives").map(read);
        let gives = gives.map(|(seconds, pictures, sound)| Probe {
            seconds,
            pictures,
            sound,
        });
        assert_eq!(found, gives, "{case}");
    }
    for case in cases::<Vec<Value>>("lines") {
        let probe = Probe {
            seconds: case["seconds"].as_f64().unwrap(),
            pictures: true,
            sound: true,
        };
        let facts = Facts::read(case["facts"].as_str().unwrap());
        let line = video::line(
            &facts,
            probe,
            read(&case["cuts"]),
            case["site"].as_str().unwrap(),
        );
        assert_eq!(line, case["gives"].as_str().unwrap());
    }
}

#[test]
fn a_failed_download_is_explained_as_the_cases_say() {
    for case in cases::<Vec<Value>>("whys") {
        let ran = Ran {
            status: read(&case["status"]),
            output: read(&case["said"]),
            ended: true,
        };
        assert_eq!(ytdlp::reason(Kind::Video, &ran), case["download"], "{case}");
        assert_eq!(ytdlp::reason(Kind::Watched, &ran), case["watch"], "{case}");
    }
}

#[test]
fn sound_is_cut_where_the_cases_say() {
    let folder = Private::new(&std::env::temp_dir(), "media-").unwrap();
    let file = folder.path().join("sound.raw");
    for case in cases::<Vec<Value>>("sounds") {
        #[expect(
            clippy::cast_possible_truncation,
            clippy::cast_sign_loss,
            reason = "a few minutes"
        )]
        let at = |seconds: f64| (seconds * 16_000.0) as usize;
        let mut samples = vec![0_i16; at(case["seconds"].as_f64().unwrap())];
        for (from, length, level) in read::<Vec<(f64, f64, i16)>>(&case["loud"]) {
            for (index, sample) in samples
                .iter_mut()
                .enumerate()
                .take(at(from + length))
                .skip(at(from))
            {
                *sample = if index % 2 == 1 { level } else { -level };
            }
        }
        let bytes: Vec<u8> = samples
            .iter()
            .flat_map(|sample| sample.to_le_bytes())
            .collect();
        fs::write(&file, bytes).unwrap();
        let sound = Sound::open(&file);
        let (mut found, mut first) = (Vec::new(), 0);
        while first < sound.samples {
            let end = sound.end_of_piece(first).unwrap();
            found.push((first, end, sound.is_quiet(first, end).unwrap()));
            first = end;
        }
        assert_eq!(
            found,
            read::<Vec<(usize, usize, bool)>>(&case["pieces"]),
            "{}",
            case["loud"]
        );
    }
}

#[test]
fn every_program_is_started_as_the_cases_say() {
    let folder = Path::new(FOLDER);
    for case in cases::<Vec<Value>>("yt_dlp") {
        let (kind, extra) = match case["kind"].as_str().unwrap() {
            "video" => (Kind::Video, vec![]),
            "audio" => (Kind::Audio, vec![]),
            _ => (Kind::Watched, vec!["--a".into(), "b".into()]),
        };
        let command = ytdlp::command(kind, folder, &extra);
        assert_eq!(command, read::<Vec<String>>(&case["command"]));
    }
    // Up to here both are the same. Then Python runs its bridge, and this program its own.
    let hour = Duration::from_secs(3600);
    let rest = [
        "--perms",
        "0755",
        "--ro-bind-data",
        "0",
        "/run/jarvis-tools",
        "--",
        "/run/jarvis-tools",
        "bridge",
        FOLDER,
        "3128",
        "/run/bridge/proxy.sock",
    ];
    for system in SYSTEMS {
        let place = system.lay();
        let expected = system.has(cases("download_sandbox"));
        let command = ytdlp::in_sandbox(place.path(), folder, Path::new("/run/s"), "unit-1", hour);
        assert_eq!(command[..expected.len()], expected);
        assert_eq!(command[expected.len()..], rest);
        for case in cases::<Vec<Value>>("watch_sandbox") {
            let (program, half) = (
                ["/usr/bin/x", "-a"].map(String::from),
                Duration::from_secs(30),
            );
            let shows = case["shows"] == true;
            let command = watch::in_sandbox(place.path(), &program, folder, shows, "unit-1", half);
            assert_eq!(command, system.has(read(&case["command"])));
        }
    }
    let source = "/in/video";
    assert_eq!(
        watch::probe_command(source),
        cases::<Vec<String>>("probe_command")
    );
    for case in cases::<Vec<Value>>("sound_commands") {
        let probe = Probe {
            seconds: 600.0,
            pictures: case["pictures"] == true,
            sound: case["sound"] == true,
        };
        let command = watch::sound_command(source, probe, read(&case["part"]), folder);
        assert_eq!(command, read::<Vec<String>>(&case["command"]));
    }
    let case: Value = cases("frames_command");
    let command = watch::frames_command(source, &read::<Vec<f64>>(&case["moments"]), folder);
    assert_eq!(command, read::<Vec<String>>(&case["command"]));
}
