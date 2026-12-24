//! What is left in the checkout when Git breaks off in the middle of a move, and what a newer version
//! says of itself. `tests/test_ctl_update.py` kills whole updates.

mod held;
mod laid_out;
mod updating;

use std::{
    fs::{self, Permissions},
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    process::Command,
    time::SystemTime,
};

use serde_json::{Value, json};
use updating::{go, lay_out};

/// The next version changes three files, brings one and drops one.
const VERSIONS: &str = r#"
mkdir remote/folder
seq 100 >remote/a; echo old >remote/b; echo old >remote/folder/c; echo gone >remote/gone
commit remote 'the third'
git -C jarvis pull --quiet
mkdir remote/fresh
seq 200 300 >remote/a; echo newer >remote/b; echo newer >remote/folder/c; rm remote/gone
echo fresh >remote/fresh/file
commit remote 'the fourth'
"#;

struct Home {
    folder: tempfile::TempDir,
    case: Value,
}

impl Home {
    fn new() -> Self {
        let folder = tempfile::tempdir().unwrap();
        let units = json!({"jarvis.service": "active", "jarvis-strata.service": "active"});
        let case = json!({"asked": ["apply"], "begin": VERSIONS, "units": units});
        lay_out(folder.path().to_str().unwrap(), &case, &Value::Null);
        Self { folder, case }
    }

    fn at(&self, name: &str) -> PathBuf {
        self.folder.path().join(name)
    }

    fn update(&self) -> Value {
        go(self.folder.path().to_str().unwrap(), &self.case)
    }

    fn git(&self, folder: &str, args: &[&str]) -> String {
        let done = Command::new("/usr/bin/git")
            .args(args)
            .current_dir(self.at(folder))
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .output()
            .unwrap();
        String::from_utf8(done.stdout).unwrap().trim().to_owned()
    }

    fn status(&self) -> String {
        self.git(
            "jarvis",
            &["status", "--porcelain", "--untracked-files=all"],
        )
    }

    /// The note of an update that was cut short before the checkout moved.
    fn cut_short(&self) {
        self.git("jarvis", &["fetch", "--quiet"]);
        let commit = |folder| self.git(folder, &["rev-parse", "HEAD"]);
        let moves = json!({"before": commit("jarvis"), "target": commit("remote"),
            "programs_before": null, "files": {}});
        let note = json!({"version": 1, "boot": "", "ran": ["voice"], "moves": moves});
        fs::create_dir_all(self.at("state/jarvis-host")).unwrap();
        let path = self.at("state/jarvis-host/update-unfinished.json");
        fs::write(&path, note.to_string()).unwrap();
        private(&path);
        fs::set_permissions(self.at("state/jarvis-host"), Permissions::from_mode(0o700)).unwrap();
    }

    fn write(&self, name: &str, holds: &str) {
        let path = self.at(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, holds).unwrap();
    }

    fn read(&self, name: &str) -> String {
        fs::read_to_string(self.at(name)).unwrap()
    }
}

fn private(path: &Path) {
    fs::set_permissions(path, Permissions::from_mode(0o600)).unwrap();
}

#[test]
fn a_move_that_breaks_off_is_put_back_before_the_services_start() {
    let home = Home::new();
    // Git finds out only when it is at that file, after it wrote others.
    let rights = |mode| {
        let folder = home.at("jarvis/folder");
        fs::set_permissions(folder, Permissions::from_mode(mode)).unwrap();
    };
    rights(0o555);
    let got = home.update();
    let err = got["err"].as_str().unwrap();
    assert_eq!(got["code"], 1, "{err}");
    assert!(err.contains("could not fast-forward"), "{err}");
    assert!(err.contains("jarvis: restored "), "{err}");
    assert_eq!(home.status(), "");
    assert_eq!(home.read("jarvis/b"), "old\n");
    assert!(!home.at("jarvis/fresh").exists());
    assert_eq!(got["left"]["jarvis.service"], "active");

    rights(0o755);
    let got = home.update();
    assert_eq!(got["code"], 0, "{}", got["err"]);
    assert_eq!(home.read("jarvis/b"), "newer\n");
}

#[test]
fn what_a_killed_git_left_half_done_is_put_back_and_no_edit_is_lost() {
    let home = Home::new();
    home.cut_short();
    let newer = home.read("remote/a");
    home.write("jarvis/a", &newer[..50]); // cut in the middle
    fs::remove_file(home.at("jarvis/b")).unwrap();
    home.write("jarvis/fresh/file", "fre");
    home.write("jarvis/folder/c", "of the user\n");
    let got = home.update();
    let err = got["err"].as_str().unwrap();
    assert_eq!(got["code"], 1, "{err}");
    assert!(err.contains("checkout is dirty"), "{err}");
    assert_eq!(home.read("jarvis/folder/c"), "of the user\n");
    assert_eq!(home.status(), "M folder/c");

    home.git("jarvis", &["checkout", "--", "folder/c"]);
    let got = home.update();
    assert_eq!(got["code"], 0, "{}", got["err"]);
    assert_eq!(
        (home.status(), home.read("jarvis/a")),
        (String::new(), newer)
    );
}

#[test]
fn a_lock_from_before_the_computer_started_goes_and_a_newer_one_stays() {
    for is_old in [true, false] {
        let home = Home::new();
        home.cut_short();
        let lock = home.at("jarvis/.git/index.lock");
        fs::write(&lock, "").unwrap();
        if is_old {
            let file = fs::File::options().write(true).open(&lock).unwrap();
            file.set_modified(SystemTime::UNIX_EPOCH).unwrap();
        }
        let got = home.update();
        assert_eq!(got["code"], i32::from(!is_old), "{}", got["err"]);
        assert_eq!(lock.exists(), !is_old);
        assert_eq!(got["err"].as_str().unwrap().contains("index.lock"), !is_old);
    }
}

#[test]
fn nothing_in_a_newer_version_gives_the_terminal_an_order() {
    let home = Home::new();
    let project = "[project]\nversion = \"9\\u001B]0;title\\u0007\"\n";
    home.write("remote/pyproject.toml", project);
    let subject = "the \x1b[2Jfifth";
    for args in [
        &["add", "--all"][..],
        &[
            "-c",
            "user.name=a",
            "-c",
            "user.email=a@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--message",
            subject,
        ],
    ] {
        home.git("remote", args);
    }
    home.git("jarvis", &["config", "color.ui", "always"]);
    let got = home.update();
    let out = got["out"].as_str().unwrap();
    assert!(out.contains("the \u{fffd}[2Jfifth"), "{out}");
    assert!(out.contains("9\u{fffd}]0;title\u{fffd}"), "{out}");
    assert!(!out.contains('\u{1b}'), "{out}");
}

#[test]
fn a_file_that_cannot_be_put_back_does_not_keep_the_voice_off() {
    let mut home = Home::new();
    // The new version puts a folder where the file was, as a full disk would keep it from its place.
    let unit = home.at("config/systemd/user/jarvis.service");
    let breaks = format!("rm '{0}'; mkdir -p '{0}/x'; exit 1", unit.display());
    home.case["at"] = json!({"jarvis-ctl health.1": breaks});
    home.write("at/jarvis-ctl_health.1", &breaks);
    let got = home.update();
    let err = got["err"].as_str().unwrap();
    assert!(err.contains("rollback failed"), "{err}");
    assert_eq!(got["left"]["jarvis.service"], "active");
    assert_eq!(home.read("jarvis/b"), "old\n");
}
