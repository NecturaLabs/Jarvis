//! Sends an announcement into the threads of T3 Code that run Jarvis, by T3 Code's own command, and
//! knows it again when it comes back as a prompt (ADR 0023). The tag that proves it is a keyed hash,
//! whose key is a private file of Jarvis.

use std::{
    collections::BTreeSet,
    fs::{self, File},
    io::{self, Read as _, Seek as _, Write as _},
    os::unix::fs::MetadataExt as _,
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

use hmac::{Hmac, KeyInit as _, Mac as _};
use jarvis_contracts::{Json, words::hex};
use jarvis_program::{
    log::{Event, Level},
    pyjson::dumps,
};
use jarvis_services::files;
use jarvis_settings::words::strip;
use jarvis_system::{folder, ran::Ran};
use rustix::process::geteuid;
use serde_json::Value;
use sha2::Sha256;

use crate::{
    Announcement, Delivery, Pushes,
    said::{LIMITS, SAID, WAITS},
    session::written,
    steps::plain,
};

const DOCTOR: &str = include_str!("../../../contracts/doctor.json");
const SETTINGS_BYTES: u64 = Json::new(DOCTOR).at("t3").at("settings_bytes").whole() as u64;
const MARK: &str = SAID.at("mark").words();
const LONGEST: usize = LIMITS.at("pushed_characters").whole();
const MOST_TAGS: usize = LIMITS.at("pushed_tags").whole();
/// For one run of the command.
const TIME: Duration = Duration::from_secs(WAITS.at("push_s").whole() as u64);
const KEY: &str = "t3-push.key";
const TAGS: &str = "t3-pushed.json";
/// Characters of a key that can be used.
const KEY_LENGTH: usize = 32;
/// Bytes of the hash that a tag holds, as twice as many digits.
const TAG_LENGTH: usize = 8;
const NUMBER_LENGTH: usize = 18;
const THREAD_LENGTH: usize = 128;

/// T3 Code on this PC.
pub struct T3 {
    /// Its command, by name or path.
    pub command: String,
    /// The one provider to send to, or "" for each that runs Jarvis.
    pub provider: String,
    /// Jarvis's state folder.
    pub state: PathBuf,
    /// T3 Code's own folder.
    pub home: PathBuf,
    /// Whether anything is sent. Its messages are known either way.
    pub is_on: bool,
}

/// An announcement in one plain line.
fn clean(words: &str) -> String {
    let words: String = plain(words).chars().take(LONGEST).collect();
    words.trim_end().to_owned() // the cut may leave a space
}

fn tag(key: &[u8], id: i64, at: i64, words: &str) -> Hmac<Sha256> {
    let mut tag = Hmac::<Sha256>::new_from_slice(key).expect("a key may have any length");
    tag.update(format!("{id}\n{at}\n{words}").as_bytes());
    tag
}

/// Takes a message apart: its number, its time, its words, and the tag it has.
fn parts(message: &str) -> Option<(Delivery, [u8; TAG_LENGTH])> {
    let (words, last) = message.strip_prefix(MARK)?.rsplit_once('\n')?;
    let last = last.strip_prefix("[announcement ")?.strip_suffix(']')?;
    let mut each = last.split('-');
    let (id, at, given) = (each.next()?, each.next()?, each.next()?);
    let number = |digits: &str| {
        let is_one =
            digits.len() <= NUMBER_LENGTH && digits.bytes().all(|byte| byte.is_ascii_digit());
        digits.parse().ok().filter(|_| is_one)
    };
    let is_digit = |byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f');
    if each.next().is_some() || given.len() != 2 * TAG_LENGTH || !given.bytes().all(is_digit) {
        return None;
    }
    let given = u64::from_str_radix(given, 16).ok()?.to_be_bytes();
    let (id, at, words) = (number(id)?, number(at)?, words.to_owned());
    Some((Delivery { id, at, words }, given))
}

impl T3 {
    /// The key that tags what Jarvis sends, made when there is none yet.
    fn key(&self) -> io::Result<String> {
        let path = self.state.join(KEY);
        let path = path.to_string_lossy();
        let usable = || -> io::Result<_> {
            let key = files::read_private(&path)?;
            let key = key.map(|key| strip(&key).to_owned());
            Ok(key.filter(|key| key.chars().count() >= KEY_LENGTH))
        };
        if let Some(key) = usable()? {
            return Ok(key);
        }
        folder::make(&self.state)?;
        let lock = files::lock_file(&format!("{path}.lock"))?;
        let found = lock.metadata()?;
        let is_mine = found.is_file() && found.uid() == geteuid().as_raw();
        if !is_mine || found.mode() & 0o7777 != files::PRIVATE {
            let why = "the lock of the announcement key must be yours alone: a file with mode 0600";
            return Err(io::Error::new(io::ErrorKind::PermissionDenied, why));
        }
        lock.lock()?;
        if let Some(key) = usable()? {
            return Ok(key); // another program made it meanwhile
        }
        let mut chance = [0; KEY_LENGTH];
        getrandom::fill(&mut chance).map_err(io::Error::other)?;
        let key = hex(&chance);
        files::write(&path, key.as_bytes(), files::PRIVATE)?;
        Ok(key)
    }

    fn message(&self, item: &Announcement) -> io::Result<String> {
        let (id, at, words) = (item.id, item.at as i64, clean(written(item)));
        let tag = tag(self.key()?.as_bytes(), id, at, &words).finalize();
        let tag = hex(&tag.into_bytes()[..TAG_LENGTH]);
        Ok(format!("{MARK}{words}\n[announcement {id}-{at}-{tag}]"))
    }

    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new(&self.command);
        command.arg("thread").args(args);
        command
    }

    /// Sends it into the newest open thread of a project that runs Jarvis. False when there is none.
    fn send(&self, project: &str, wanted: &BTreeSet<String>, message: &str) -> bool {
        let mut list = self.command(&["list", "--project", project, "--json"]);
        let listed = Ran::of(&mut list, TIME).ok().filter(Ran::succeeded);
        let threads = listed.and_then(|listed| serde_json::from_slice(&listed.out).ok());
        let threads: Vec<Value> = threads.unwrap_or_default();
        let mut newest = threads.iter().filter_map(|thread| {
            let provider = thread["providerInstanceId"].as_str()?;
            let is_meant = wanted.contains(provider) && thread["settled"] != true;
            let id = thread["threadId"].as_str()?;
            (is_meant && is_thread(id)).then_some(id)
        });
        let Some(thread) = newest.next() else {
            return false;
        };
        let mut send = self.command(&["send", thread, "-"]);
        match Ran::told(&mut send, message.as_bytes(), TIME) {
            Ok(ran) => ran.succeeded(),
            Err(error) => {
                // One that took too long may have come through, and none is shown twice.
                let is_late = error.kind() == io::ErrorKind::TimedOut;
                if is_late {
                    let words = "T3 Code did not say in time whether it took an announcement";
                    Event::new(Level::Warning, "acp.announcement.unsure", words).write();
                }
                is_late
            }
        }
    }

    /// Changes the list of what was sent, which all programs of Jarvis share.
    fn tags<T>(&self, change: impl FnOnce(&mut Vec<String>) -> T) -> io::Result<T> {
        let path = self.state.join(TAGS);
        let mut file: File = files::lock_file(&path.to_string_lossy())?;
        file.lock()?;
        let mut text = String::new();
        // A damaged list begins anew.
        let _ = file.read_to_string(&mut text);
        let mut tags: Vec<String> = serde_json::from_str(&text).unwrap_or_default();
        let done = change(&mut tags);
        tags.drain(..tags.len().saturating_sub(MOST_TAGS));
        file.rewind()?;
        file.set_len(0)?;
        file.write_all(dumps(&tags.into()).as_bytes())?;
        Ok(done)
    }

    /// Notes that something is sent now. False when it was before, by any program.
    fn claim(&self, tag: &str) -> io::Result<bool> {
        self.tags(|tags| {
            let is_new = !tags.iter().any(|sent| sent == tag);
            if is_new {
                tags.push(tag.to_owned());
            }
            is_new
        })
    }
}

impl Pushes for T3 {
    fn push(
        &self,
        item: &Announcement,
        projects: &BTreeSet<String>,
    ) -> io::Result<BTreeSet<String>> {
        let mut wanted = BTreeSet::new();
        if self.is_on {
            wanted = providers(&self.home);
        }
        if !self.provider.is_empty() {
            wanted.retain(|provider| *provider == self.provider);
        }
        let mut sent = BTreeSet::new();
        if wanted.is_empty() {
            return Ok(sent);
        }
        let message = self.message(item)?;
        for project in projects {
            let tag = format!("{}-{}@{project}", item.id, item.at as i64);
            if self.claim(&tag)? && !self.send(project, &wanted, &message) {
                self.tags(|tags| tags.retain(|sent| *sent != tag))?; // another may try
                continue;
            }
            sent.insert(project.clone());
        }
        Ok(sent)
    }

    fn is_marked(&self, prompt: &str) -> bool {
        // Python's idea of a space.
        strip(prompt).starts_with(strip(MARK))
    }

    fn verified(&self, prompt: &str) -> Option<Delivery> {
        let (item, given) = parts(prompt)?;
        if item.words.is_empty() || item.words != clean(&item.words) {
            return None;
        }
        let key = self.key().ok()?;
        let tag = tag(key.as_bytes(), item.id, item.at, &item.words);
        tag.verify_truncated_left(&given).is_ok().then_some(item)
    }
}

/// Whether T3 Code makes such an ID. It must not read as an option of its command.
fn is_thread(id: &str) -> bool {
    let is_plain = |byte: u8| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-');
    let is_begun = id.starts_with(|first: char| first.is_ascii_alphanumeric());
    is_begun && id.len() <= THREAD_LENGTH && id.bytes().all(is_plain)
}

/// The providers of T3 Code, whose folder is `home`, that run Jarvis. Nothing else of its settings is
/// looked at.
pub fn providers(home: &Path) -> BTreeSet<String> {
    let file = home.join("userdata/settings.json");
    let is_short = fs::metadata(&file).is_ok_and(|found| found.len() <= SETTINGS_BYTES);
    let read = is_short.then(|| fs::read(file).ok()).flatten();
    let read = read.and_then(|text| serde_json::from_slice(&text).ok());
    let read: Value = read.unwrap_or_default();
    let knows: Value = serde_json::from_str(DOCTOR).unwrap_or_default();
    // What T3 Code starts Jarvis with, the arguments of each kind.
    let arguments = knows["t3"]["arguments"].as_array();
    let all = read["providerInstances"].as_object().into_iter().flatten();
    let runs_jarvis = |(_, entry): &(&String, &Value)| {
        let config = &entry["config"];
        let program = config["commandPath"].as_str().map(Path::new);
        let name = program.and_then(Path::file_name);
        let is_jarvis = name.is_some_and(|name| name.as_encoded_bytes().starts_with(b"jarvis"));
        is_jarvis && arguments.is_some_and(|all| all.contains(&config["commandArgs"]))
    };
    all.filter(runs_jarvis)
        .map(|(name, _)| name.clone())
        .collect()
}

#[cfg(test)]
mod tests {
    use std::{os::unix::fs::PermissionsExt as _, thread};

    use serde_json::json;
    use tempfile::TempDir;

    use super::*;

    /// A stand-in for T3 Code's command, which notes each call and what it was told.
    const COMMAND: &str = r#"#!/bin/sh
cd "$(dirname "$0")" || exit 9
printf '%s\n' "$*" >>calls
case "$2" in
list) cat threads ;;
send) cat >>told; [ ! -e refuses ] ;;
esac
"#;

    struct Place(TempDir, T3);

    fn place(threads: &Value) -> Place {
        let place = tempfile::tempdir().unwrap();
        let at = |name: &str| place.path().join(name);
        fs::create_dir(at("userdata")).unwrap();
        let runs = |program: &str, args: Value| {
            let config = json!({"commandPath": program, "commandArgs": args});
            json!({"config": config})
        };
        let settings = json!({"providerInstances": {
            "mine": runs("/usr/bin/jarvisctl", json!(["acp"])),
            "coding": runs("jarvisctl", json!(["acp", "--coding"])),
            "other": runs("/usr/bin/other", json!(["acp"])),
            "chat": runs("jarvisctl", json!(["chat"])),
            "none": 3,
        }});
        fs::write(at("userdata/settings.json"), settings.to_string()).unwrap();
        fs::write(at("threads"), threads.to_string()).unwrap();
        fs::write(at("t3"), COMMAND).unwrap();
        fs::set_permissions(at("t3"), fs::Permissions::from_mode(0o700)).unwrap();
        let t3 = T3 {
            command: at("t3").to_str().unwrap().into(),
            provider: String::new(),
            state: at("state"),
            home: place.path().into(),
            is_on: true,
        };
        Place(place, t3)
    }

    fn of(id: &str, provider: &str) -> Value {
        json!({"threadId": id, "providerInstanceId": provider, "settled": false})
    }

    fn tea(id: i64) -> Announcement {
        Announcement {
            id,
            at: 12.7,
            kind: "reminder".into(),
            words: "Reminder: tea\nis ready".into(),
        }
    }

    impl Place {
        fn read(&self, name: &str) -> String {
            fs::read_to_string(self.0.path().join(name)).unwrap_or_default()
        }

        fn push(&self, item: &Announcement, projects: &[&str]) -> Vec<String> {
            let projects = projects.iter().map(ToString::to_string).collect();
            self.1.push(item, &projects).unwrap().into_iter().collect()
        }
    }

    #[test]
    fn an_announcement_goes_once_into_the_newest_open_thread_that_runs_jarvis() {
        let mut settled = of("settled", "mine");
        settled["settled"] = true.into();
        let threads = [
            json!(null),
            of("--help", "mine"),
            of("else", "other"),
            settled,
            of("right_1", "coding"),
            of("older", "mine"),
        ];
        let place = place(&json!(threads));
        assert_eq!(place.push(&tea(1), &["/a b"]), ["/a b"]);
        assert_eq!(place.push(&tea(1), &["/a b"]), ["/a b"]); // as by another program
        let calls = "thread list --project /a b --json\nthread send right_1 -\n";
        assert_eq!(place.read("calls"), calls);

        let told = place.read("told");
        assert!(
            told.starts_with("⟲ Jarvis: tea is ready\n[announcement 1-12-"),
            "{told}"
        );
        assert!(place.1.is_marked(&told));
        let known = place.1.verified(&told).unwrap();
        assert_eq!((known.id, known.at, &*known.words), (1, 12, "tea is ready"));
        assert_eq!(place.read("state/t3-pushed.json"), r#"["1-12@/a b"]"#);
    }

    #[test]
    fn one_that_was_not_taken_may_be_sent_again() {
        let place = place(&json!([of("one", "mine")]));
        let refuses = place.0.path().join("refuses");
        fs::write(&refuses, "").unwrap();
        assert!(place.push(&tea(1), &["/a"]).is_empty());
        assert_eq!(place.read("state/t3-pushed.json"), "[]");
        fs::remove_file(refuses).unwrap();
        assert_eq!(place.push(&tea(1), &["/a"]), ["/a"]);
    }

    #[test]
    fn nothing_runs_when_it_is_off_or_no_provider_runs_jarvis() {
        let mut place = place(&json!([of("one", "mine")]));
        place.1.provider = "other".into();
        assert!(place.push(&tea(1), &["/a"]).is_empty());
        (place.1.provider, place.1.is_on) = (String::new(), false);
        assert!(place.push(&tea(1), &["/a"]).is_empty());
        assert_eq!(place.read("calls"), "");

        // Neither is it an error when there is no such command.
        place.1.is_on = true;
        place.1.command = "/nonexistent/t3".into();
        assert!(place.push(&tea(1), &["/a"]).is_empty());
        // The one that was picked gets it, and no other.
        place.1.command = place.0.path().join("t3").to_str().unwrap().into();
        place.1.provider = "coding".into();
        assert!(place.push(&tea(1), &["/a"]).is_empty());
        place.1.provider = "mine".into();
        assert_eq!(place.push(&tea(1), &["/a"]), ["/a"]);
    }

    #[test]
    fn a_message_that_was_changed_is_no_longer_jarvis_own() {
        let Place(folder, t3) = &place(&json!([]));
        let message = t3.message(&tea(1)).unwrap();
        assert!(t3.verified(&message).is_some());
        let mut letters: Vec<char> = message.chars().collect();
        for at in 0..letters.len() {
            let letter = std::mem::replace(&mut letters[at], '7');
            if letter != '7' {
                let changed: String = letters.iter().collect();
                assert_eq!(t3.verified(&changed), None, "{changed}");
            }
            letters[at] = letter;
        }
        for changed in [
            format!("{message}\n"),
            format!(" {message}"),
            message.replace("tea", "tea "),
        ] {
            assert_eq!(t3.verified(&changed), None, "{changed}");
        }
        let huge = format!(
            "{MARK}hi\n[announcement {}-1-aaaaaaaaaaaaaaaa]",
            "9".repeat(5000)
        );
        assert_eq!(t3.verified(&huge), None);

        // Nor is one of another Jarvis.
        fs::write(
            folder.path().join("state").join(KEY),
            "x".repeat(KEY_LENGTH),
        )
        .unwrap();
        assert_eq!(t3.verified(&message), None);
    }

    #[test]
    fn words_that_are_cut_at_a_space_are_still_known() {
        let place = place(&json!([]));
        let mut item = tea(1);
        item.words = "x".repeat(LONGEST - 1) + " and more";
        let message = place.1.message(&item).unwrap();
        let words = place.1.verified(&message).unwrap().words;
        assert_eq!(words, "x".repeat(LONGEST - 1));
    }

    #[test]
    fn the_key_is_private_made_once_and_never_through_a_link() {
        let place = place(&json!([]));
        let (state, t3) = (place.0.path().join("state"), &place.1);
        let made = thread::scope(|scope| {
            let each: Vec<_> = (0..8).map(|_| scope.spawn(|| t3.key().unwrap())).collect();
            each.into_iter()
                .map(|one| one.join().unwrap())
                .collect::<BTreeSet<_>>()
        });
        assert_eq!(made.len(), 1);
        let mode = |name: &str| fs::metadata(state.join(name)).unwrap().mode() & 0o777;
        assert_eq!((mode(KEY), mode("t3-push.key.lock")), (0o600, 0o600));

        fs::write(state.join(KEY), "short").unwrap();
        assert_eq!(t3.key().unwrap().len(), 2 * KEY_LENGTH);

        fs::set_permissions(state.join(KEY), fs::Permissions::from_mode(0o644)).unwrap();
        assert!(t3.key().is_err());
        fs::remove_file(state.join(KEY)).unwrap();
        let lock = state.join("t3-push.key.lock");
        fs::set_permissions(&lock, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(t3.key().is_err());
        fs::remove_file(&lock).unwrap();
        std::os::unix::fs::symlink("/dev/null", &lock).unwrap();
        assert!(t3.key().is_err());
        assert!(!state.join(KEY).exists());
    }

    #[test]
    fn a_damaged_list_begins_anew_and_a_long_one_loses_its_oldest() {
        let place = place(&json!([]));
        fs::create_dir(place.0.path().join("state")).unwrap();
        for damaged in ["{", "3", "\"words\"", &"[".repeat(100_000), "\u{0}"] {
            fs::write(place.0.path().join("state").join(TAGS), damaged).unwrap();
            assert!(place.1.claim("one").unwrap());
            assert!(!place.1.claim("one").unwrap());
        }
        for number in 0..MOST_TAGS {
            assert!(place.1.claim(&number.to_string()).unwrap());
        }
        assert!(place.1.claim("one").unwrap());
        assert!(!place.1.claim("1").unwrap());
    }
}
