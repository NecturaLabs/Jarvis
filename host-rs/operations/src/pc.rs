//! What is there on the PC that Jarvis runs on, for whoever offers the tools there. All of it waits for
//! the disk.

use std::path::{Path, PathBuf};

use jarvis_services::{Mode, Place, Role, Strata, builds::find, model_title, workspace};
use jarvis_settings::folders::SYSTEM;
use jarvis_tools_about::Files;
use jarvis_tools_guides::shelf::Shelf;
use jarvis_tools_pc::boundary::{Boundary, Opened};
use serde::Deserialize as _;
use serde_json::{Map, Value};

use crate::{contract::elsewhere, offer::There};

/// What closes off a command of coding mode.
const BWRAP: &str = "/usr/bin/bwrap";
/// Below `data_dir`.
const PLUGINS: &str = "plugins";

/// Where the file tools may read and write under these settings. Jarvis's own folder is made with
/// `makes` when it is missing. `None` when the settings name one that may not be it.
pub fn boundary(values: &Map<String, Value>, place: &Place, makes: bool) -> Option<Boundary> {
    let opened = Opened::deserialize(&values["files"]).ok()?;
    let opened = match place.sandbox {
        true => opened.in_sandbox(),
        false => opened,
    };
    let home = place.home();
    let mut shut = protected(values, place)?;
    jarvis_settings::workspace(&opened.workspace, home, &shut).ok()?;
    shut.extend(SYSTEM.map(PathBuf::from));
    let has_workspace = workspace::trouble(&opened.workspace(home), makes).is_none();
    Some(Boundary::of(&opened, home, &shut, has_workspace))
}

/// Jarvis's own settings files, read in at most `letters`.
pub fn own_files(
    values: &Map<String, Value>,
    place: &Place,
    boundary: Boundary,
    letters: usize,
) -> Option<Files> {
    let strata = Strata::read(values, Mode::Normal)?;
    Some(Files {
        config: place.config.clone().into(),
        live_config: place.live_config().into(),
        sandbox_config: place.sandbox.then(|| place.config.clone().into()),
        units: place.unit_folder().into(),
        run_config: (strata.mode != Role::Remote).then(|| strata.run_config.into()),
        boundary,
        letters,
    })
}

impl There {
    /// What is there for these settings, where files are opened within `boundary`. What only a voice
    /// service that runs has, whoever runs it adds.
    pub fn of_pc(values: &Map<String, Value>, place: &Place, boundary: &Boundary) -> Option<Self> {
        let browser = elsewhere("doctor.browser.program")?.as_str()?;
        let own = Path::new(&place.config).join("skills");
        let files = own_files(values, place, boundary.clone(), 0)?.readable();
        Some(Self {
            browser: find(browser, place).is_some(),
            bwrap: Path::new(BWRAP).is_file(),
            disk_health: values["tools"]["processes"] == "rust",
            workspace: boundary
                .workspace
                .as_deref()
                .map(|folder| boundary.show(folder)),
            only_workspace: boundary.is_only_workspace(),
            opens_every_name: boundary.opens_every_name,
            guides: Shelf::of_desktop(&own, &plugins(values)?, values["plugins"].clone())?,
            own_files: files.into_iter().map(str::to_owned).collect(),
            coding_title: model_title(&Strata::read(values, Mode::Coding)?).unwrap_or_default(),
            can_switch: true,
            switch_loads: true,
            ..Self::default()
        })
    }
}

/// Jarvis's own folders, which no call reads or writes: what is there steers it.
pub fn protected(values: &Map<String, Value>, place: &Place) -> Option<Vec<PathBuf>> {
    let mut folders = place.protected();
    folders.push(plugins(values)?);
    Some(folders)
}

fn plugins(values: &Map<String, Value>) -> Option<PathBuf> {
    Some(Path::new(values["data_dir"].as_str()?).join(PLUGINS))
}
