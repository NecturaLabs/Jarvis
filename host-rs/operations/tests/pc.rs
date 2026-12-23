//! What is found on a PC. `examples/looked.rs` compares it with what Python finds.

use std::{
    fs,
    os::unix::fs::{PermissionsExt as _, symlink},
    path::{Path, PathBuf},
};

use jarvis_operations::{There, pc::boundary};
use jarvis_services::Place;
use jarvis_settings::folders::{Folders, real};
use serde_json::{Map, Value};
use tempfile::TempDir;

struct Home {
    kept: TempDir,
    folders: Folders,
}

impl Home {
    fn new() -> Self {
        let kept = tempfile::tempdir().unwrap();
        let home = real(kept.path());
        let folders = Folders {
            config: home.join(".config"),
            state: home.join(".local/state"),
            data: home.join(".local/share"),
            home,
        };
        fs::create_dir_all(folders.config.join("jarvis-host/sandbox")).unwrap();
        Self { kept, folders }
    }

    fn path(&self, name: &str) -> PathBuf {
        real(self.kept.path()).join(name)
    }

    fn place(&self, sandbox: bool) -> Place {
        Place::new(&self.folders, sandbox, Path::new("/none/bin/python")).unwrap()
    }

    fn settings(&self, text: &str) -> Map<String, Value> {
        jarvis_settings::parse(text, &self.folders).unwrap().values
    }
}

#[test]
fn a_folder_that_is_a_link_is_not_jarviss_however_it_is_written() {
    let home = Home::new();
    fs::create_dir(home.path("elsewhere")).unwrap();
    symlink(home.path("elsewhere"), home.path("own")).unwrap();
    for written in ["~/own", "~/own/", "~//own/.", "~/own//"] {
        let settings = home.settings(&format!("[files]\nworkspace = \"{written}\"\n"));
        let boundary = boundary(&settings, &home.place(false), true).unwrap();
        assert_eq!(boundary.workspace, None, "{written}");
        let there = There::of_pc(&settings, &home.place(false), &boundary).unwrap();
        assert_eq!(there.workspace, None, "{written}");
    }
}

#[test]
fn a_missing_folder_is_made_only_when_it_is_wanted() {
    let home = Home::new();
    let settings = home.settings("");
    let own = home.path("Documents/Jarvis");
    let looked = boundary(&settings, &home.place(false), false).unwrap();
    assert!(!own.exists());
    let made = boundary(&settings, &home.place(false), true).unwrap();
    let mode = fs::metadata(&own).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o700);
    assert_eq!(
        [looked.workspace, made.workspace],
        [Some(own.clone()), Some(own)]
    );
}

#[test]
fn the_second_profile_opens_nothing_of_the_users() {
    let home = Home::new();
    let settings = home.settings(
        "[files]\nread_roots = [\"/\"]\nwrite_roots = [\"~\"]\nworkspace = \"~/mine\"\n\
         deny = [\"diary*\"]\n",
    );
    let sandbox = boundary(&settings, &home.place(true), false).unwrap();
    let own = home.path("Documents/Jarvis-sandbox");
    assert_eq!(sandbox.read_roots, [Path::new("/usr/share/omarchy"), &own]);
    assert_eq!(sandbox.write_roots, [own]);
    assert_eq!(sandbox.hidden_allow, [""; 0]);
    assert_eq!(sandbox.deny, ["diary*"]);
}

#[test]
fn what_the_user_shuts_is_shut_under_every_way_there() {
    let home = Home::new();
    fs::create_dir_all(home.path("real [1]/notes")).unwrap();
    symlink(home.path("real [1]"), home.path("way")).unwrap();
    let settings = home
        .settings("[files]\ndeny = [\"~/way/notes/\", \"way/*.md\", \"/data//x\", \" diary* \"]\n");
    let boundary = boundary(&settings, &home.place(false), false).unwrap();
    let at = real(home.kept.path()).display().to_string();
    let shut = [
        format!("{at}/real [[]1]/notes"),
        format!("{at}/real [[]1]/*.md"),
        "/data/x".to_owned(),
    ];
    assert_eq!(boundary.deny_paths, shut);
    assert_eq!(boundary.deny, ["diary*"]);
    assert!(boundary.is_secret(&home.path("real [1]/notes/a.txt")));
    assert!(boundary.is_secret(&home.path("real [1]/b.md")));
    assert!(!boundary.is_secret(&home.path("real [1]/b.txt")));
}

#[test]
fn jarviss_own_folder_may_not_lie_among_its_plugins() {
    let home = Home::new();
    let folder = home.path("data");
    let text = |workspace: &str| {
        format!(
            "data_dir = \"{}\"\n[files]\nworkspace = \"{workspace}\"\n",
            folder.display()
        )
    };
    let refused = home.settings(&text("~/data/plugins/own"));
    assert!(boundary(&refused, &home.place(false), false).is_none());
    let taken = home.settings(&text("~/data-of-mine"));
    assert!(boundary(&taken, &home.place(false), false).is_some());
}
