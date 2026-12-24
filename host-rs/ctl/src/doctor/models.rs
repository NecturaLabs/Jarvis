//! The model files: which release each one is, and whether the singer's runner is the pinned one.

use std::{
    collections::HashMap,
    fs::{self, Metadata},
    io,
    os::unix::fs::PermissionsExt as _,
    path::Path,
    sync::LazyLock,
};

use jarvis_contracts::LIMITS;
use jarvis_services::{Mode, Role, Strata, builds, read_run_config, reason, setup::quoted};
use jarvis_settings::folders::pure;
use serde::Deserialize;
use serde_json::Value;

use crate::doctor::{
    Known,
    digests::{Digests, Progress},
    sound::{singing_voice as sings, text, wake},
    words::{Check, KNOWS, Part, say},
};

/// Tells speech from silence.
pub const DETECTOR: &str = "vad/silero_vad.onnx";
pub const KOKORO: &str = "kokoro";
const BLUETTS: &str = "bluetts";
const POCKETTTS: &str = "pockettts";
const EXECUTABLE: u32 = 0o100;

/// `contracts/models.json`.
#[derive(Deserialize)]
struct Listed {
    known: Vec<Release>,
    /// The files that each engine's voices need.
    voices: HashMap<String, Vec<String>>,
    singer: Singer,
}

/// One file of a release.
#[derive(Deserialize)]
struct Release {
    role: String,
    project: String,
    version: String,
    licence: String,
    /// The detector's is in the limits, where the web page finds it, too.
    sha256: Option<String>,
    #[serde(default)]
    file: String,
}

#[derive(Deserialize)]
struct Singer {
    folder: String,
    model: String,
    runner_folder: String,
    runner: String,
    files: Vec<Pinned>,
}

#[derive(Deserialize)]
struct Pinned {
    name: String,
    size: u64,
    sha256: String,
}

static LISTED: LazyLock<Listed> = LazyLock::new(|| {
    #[expect(
        clippy::expect_used,
        reason = "the file is part of the program, and tests read it"
    )]
    serde_json::from_str(include_str!("../../../../contracts/models.json"))
        .expect("the model files")
});

impl Release {
    fn is(&self, digest: &str) -> bool {
        const DETECTOR: &str = LIMITS.at("speech_detector").at("sha256").words();
        self.sha256.as_deref().unwrap_or(DETECTOR) == digest
    }
}

/// What reading the model files showed.
#[derive(Debug, Default)]
pub struct Read {
    pub sing: Part,
    /// The files that cannot be read.
    pub unread: Part,
    /// The files that are a release's.
    pub verified: Vec<String>,
    /// Those that are of none.
    pub unknown: Vec<String>,
}

/// Compares the files with their releases. With `quick` only those of the singer's runner, which is
/// not started otherwise.
pub fn read(known: &Known, quick: bool, progress: Progress) -> Read {
    let mut digests = Digests::of(&known.place, progress);
    let mut read = Read {
        sing: sing(known, &mut digests),
        ..Read::default()
    };
    if !quick {
        for (role, path) in files(known) {
            compare(&role, &path, &mut digests, &mut read);
        }
    }
    digests.save(!quick);
    read
}

fn compare(role: &str, path: &str, digests: &mut Digests, read: &mut Read) {
    let file = Path::new(path);
    if !file.is_file() {
        return;
    }
    let digest = match digests.sha256(file, true) {
        Ok(digest) => digest,
        Err(why) => {
            let about = [("path", path), ("why", &reason(&why))];
            let check = Check::of(false, "unread", "unread_fix", &about);
            return read.unread.check(check);
        }
    };
    let name = file.file_name().unwrap_or_default().to_string_lossy();
    let mut releases = LISTED.known.iter();
    let release = releases.find(|one| one.role == role && one.is(&digest));
    match release {
        None => {
            let about = [("name", &*name), ("digest", &digest)];
            read.unknown.push(say("unknown_release", &about));
        }
        Some(release) => {
            let about = [
                ("name", &*name),
                ("project", &release.project),
                ("version", &release.version),
                ("licence", &release.licence),
            ];
            read.verified.push(say("release", &about));
        }
    }
}

/// The files of known releases that are in use, each with its role.
fn files(known: &Known) -> Vec<(String, String)> {
    let mut files: Vec<_> = wake_files(known);
    files.push(("vad".into(), known.data(DETECTOR)));
    let voice = voice(known);
    if let Some((engine, _)) = voice.split_once(':') {
        let begin = format!("{engine}-");
        let of = LISTED
            .known
            .iter()
            .filter(|one| one.role.starts_with(&begin));
        files.extend(of.map(|one| (one.role.clone(), known.data(&one.file))));
    }
    if is_on(known) {
        if !is_kokoro(&voice) {
            let pinned = [("kokoro-model", 0), ("kokoro-voices", 1)];
            let own = voice_files(known, Some(&format!("{KOKORO}:")));
            files.extend(pinned.map(|(role, at)| (role.to_owned(), own[at].clone())));
        }
        if known.values["sing"]["engine"] != "speech" {
            let (runner, model) = singer(known);
            files.push(("soulx-binary".into(), runner));
            files.push(("soulx-model".into(), model));
        }
    }
    let strata = Strata::of(&known.values, Mode::Normal);
    if strata.mode == Role::Local && strata.pictures {
        let reader = read_run_config(&strata).ok();
        let reader = reader.and_then(|run| run.picture_reader());
        files.extend(reader.map(|reader| ("vision".to_owned(), reader)));
    }
    files
}

fn wake_files(known: &Known) -> Vec<(String, String)> {
    let (_, there) = wake(known);
    there
        .into_iter()
        .map(|file| ("wake".to_owned(), file))
        .collect()
}

/// The voice that makes the speech: under one that is converted, the voice it is made from.
fn voice(known: &Known) -> String {
    let audio = &known.values["audio"];
    let voice = text(&audio["voice"]);
    let voice = match voice.strip_prefix("rvc:") {
        Some(name) => text(&audio["rvc"]["voices"][name]["base"]),
        None => voice,
    };
    voice.to_owned()
}

fn is_kokoro(voice: &str) -> bool {
    voice
        .split_once(':')
        .is_some_and(|(engine, _)| engine == KOKORO)
}

/// The Kokoro voice that sings: the one that speaks, if it is Kokoro's.
pub fn singing_voice(known: &Known) -> String {
    let voice = voice(known);
    match voice.split_once(':') {
        Some((KOKORO, name)) => name.to_owned(),
        _ => KNOWS.singing_voice.clone(),
    }
}

/// The files a voice needs: this one, or the one that speaks.
pub fn voice_files(known: &Known, named: Option<&str>) -> Vec<String> {
    let voice = named.map_or_else(|| voice(known), str::to_owned);
    let folder = known.data("voices");
    let of = |engine: &str| {
        let files = LISTED.voices.get(engine).into_iter().flatten();
        files
            .map(|file| format!("{folder}/{engine}/{file}"))
            .collect()
    };
    let with = |engine: &str, name: &str, ending: &str| {
        let mut files: Vec<String> = of(engine);
        let own = &known.values["audio"][engine]["voices"][name]["file"];
        files.push(match own.as_str() {
            Some(own) => own.to_owned(),
            None => format!("{folder}/{engine}/voices/{name}.{ending}"),
        });
        files
    };
    match voice.split_once(':') {
        Some((KOKORO, _)) => of(KOKORO),
        Some((BLUETTS, name)) => with(BLUETTS, name, "json"),
        Some((POCKETTTS, name)) => with(POCKETTTS, name, "npz"),
        _ => {
            // A path of the user's own stands for itself.
            let file = match voice.starts_with('/') {
                true => pure(&voice),
                false => format!("{folder}/{voice}"),
            };
            vec![format!("{file}.onnx"), format!("{file}.onnx.json")]
        }
    }
}

fn is_on(known: &Known) -> bool {
    known.values["boundaries"]["classes"]["sing"] != "deny"
}

/// The singer's runner and model.
fn singer(known: &Known) -> (String, String) {
    let Singer {
        folder,
        model,
        runner_folder,
        runner,
        ..
    } = &LISTED.singer;
    let folder = known.data(folder);
    let runner = format!("{folder}/{runner_folder}/{runner}");
    (runner, format!("{folder}/{model}"))
}

/// Who sings, and whether its files are in place.
fn sing(known: &Known, digests: &mut Digests) -> Part {
    let mut part = Part::default();
    if !is_on(known) {
        part.note("sing_off", &[]);
        return part;
    }
    part.check(sings(known));
    let (runner, model) = singer(known);
    let engine: &Value = &known.values["sing"]["engine"];
    let runs = Path::new(&runner).is_file();
    let has_model = Path::new(&model).is_file();
    if engine == "soulx" {
        for (path, there) in [(&runner, runs), (&model, has_model)] {
            part.check(Check::of(there, "file", "sing_fix", &[("path", path)]));
        }
    }
    let parent = |path: &str| {
        path.rsplit_once('/')
            .map_or("", |(parent, _)| parent)
            .to_owned()
    };
    if engine != "speech" && runs {
        part.check(Check::new(
            builds::runs(Path::new(&runner)),
            say("sing_executable", &[("path", &runner)]),
            say("sing_executable_fix", &[("path", &quoted(&runner))]),
        ));
        let folder = parent(&runner);
        let why = runner_problem(&folder, digests);
        let shown = why.as_ref().map(|why| format!(" ({why})"));
        let about = [
            ("folder", &*folder),
            ("why", shown.as_deref().unwrap_or_default()),
        ];
        part.check(Check::of(
            why.is_none(),
            "sing_runner",
            "sing_runner_fix",
            &about,
        ));
    } else if engine == "auto" && !(runs && has_model) {
        part.note("sing_speaks", &[("folder", &parent(&model))]);
    }
    part
}

/// Why the folder does not hold the runner as it was released: each of its files a regular one of
/// the same size and the same bytes.
fn runner_problem(folder: &str, digests: &mut Digests) -> Option<String> {
    let is_folder = fs::symlink_metadata(folder).is_ok_and(|found| found.is_dir());
    if !is_folder {
        return Some(say("runner_folder", &[("folder", folder)]));
    }
    let mut files = LISTED.singer.files.iter();
    files.find_map(|pinned| file_problem(folder, pinned, digests))
}

fn file_problem(folder: &str, pinned: &Pinned, digests: &mut Digests) -> Option<String> {
    let name = ("name", pinned.name.as_str());
    let path = Path::new(folder).join(&pinned.name);
    let is_whole = |found: &Metadata| found.is_file() && found.len() == pinned.size;
    let looked = fs::symlink_metadata(&path).and_then(|found| {
        let digest = is_whole(&found).then(|| digests.sha256(&path, false));
        Ok((found, digest.transpose()?))
    });
    let (found, digest) = match looked {
        Ok(looked) => looked,
        Err(why) if why.kind() == io::ErrorKind::NotFound => {
            return Some(say("runner_missing", &[name]));
        }
        Err(why) => {
            let why = reason(&why);
            return Some(say("runner_unread", &[name, ("why", &why)]));
        }
    };
    if !found.is_file() {
        return Some(say("runner_kind", &[name]));
    }
    if found.len() != pinned.size {
        let (size, wanted) = (found.len().to_string(), pinned.size.to_string());
        let about = [name, ("size", &*size), ("wanted", &wanted)];
        return Some(say("runner_size", &about));
    }
    if pinned.name == LISTED.singer.runner && found.permissions().mode() & EXECUTABLE == 0 {
        return Some(say("runner_mode", &[name]));
    }
    (digest.as_ref() != Some(&pinned.sha256)).then(|| say("runner_other", &[name]))
}

#[cfg(test)]
mod tests {
    use std::fs::Permissions;

    use super::*;

    #[test]
    fn the_runner_as_it_was_released_is_right_and_must_be_allowed_to_run() {
        let folder = tempfile::tempdir().unwrap();
        let pinned = Pinned {
            name: LISTED.singer.runner.clone(),
            size: 5,
            // Of "whole".
            sha256: "5d5766cf2d78701614200418ee1450690d9af12c84d52545e4802f001ad53099".into(),
        };
        let path = folder.path().join(&pinned.name);
        let problem = |content: &str, mode: u32| {
            fs::write(&path, content).unwrap();
            fs::set_permissions(&path, Permissions::from_mode(mode)).unwrap();
            let folder = folder.path().to_str().unwrap();
            file_problem(folder, &pinned, &mut Digests::none())
        };
        let name = ("name", &*pinned.name);
        assert_eq!(problem("whole", 0o700), None);
        assert_eq!(problem("whole", 0o600), Some(say("runner_mode", &[name])));
        assert_eq!(problem("wrong", 0o700), Some(say("runner_other", &[name])));
    }
}
