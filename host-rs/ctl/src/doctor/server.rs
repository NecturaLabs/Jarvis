//! The model server: its run config and files, the memory it needs, and what it says of itself.

use std::{fs, io::ErrorKind, path::Path, time::Duration};

use crate::{
    doctor::{
        Known, Wants,
        sound::text,
        words::{Check, KNOWS, Part, say},
    },
    server::Server,
    status,
};
use jarvis_services::{
    Mode, Role, RunConfig, Strata, control_in_use, efforts, holds, keys, memory, mode,
    read_run_config, strata_profile, trouble, units::STRATA, version_key,
};
use jarvis_settings::is_this_computer;
use jarvis_system::ran::Ran;

/// How long the server may take to start, with `--wait`.
pub const STARTS: Duration = Duration::from_secs(30);
const AGAIN: Duration = Duration::from_millis(250);
const LIMIT: Duration = Duration::from_secs(5);
/// So many characters are shown of the state that a server tells. A real one is a word.
const STATE: usize = 100;

/// How this Jarvis is set up.
fn setup(role: Role) -> &'static str {
    match role {
        Role::Local => "setup",
        Role::Remote => "setup_remote",
        Role::Backend => "setup_backend",
    }
}

/// The config file, the key, and where only the server lives its unit.
pub fn settings(known: &Known) -> Part {
    let strata = &known.strata;
    let file = known.place.settings_file();
    let there = Path::new(&file).is_file();
    let mut part = Part::from(Check::of(there, "config", "setup", &[("path", &file)]));
    part.check(match keys::read(strata, &known.place) {
        // Setup refuses that file, too.
        Err(why) if why.kind() == ErrorKind::PermissionDenied => {
            let why = trouble(&why, &strata.key_file(&known.place));
            Check::of(false, "key_refused", "key_refused_fix", &[("why", &why)])
        }
        key => {
            let has_key = key.ok().flatten().is_some_and(|key| !key.is_empty());
            Check::of(has_key, "key", setup(strata.mode), &[])
        }
    });
    if strata.mode == Role::Backend {
        let unit = format!("{}/{STRATA}", known.place.unit_folder());
        let there = Path::new(&unit).is_file();
        let about = [("path", &*unit)];
        part.check(Check::of(there, "backend_unit", "setup_backend", &about));
    }
    part
}

/// What the run configs of both modes name.
pub fn model(known: &Known) -> Part {
    let mut part = Part::default();
    if known.strata.mode == Role::Local {
        // An older Jarvis saved the address with the port of its day.
        let address = text(&known.values["model"]["base_url"]);
        let port = known.strata.port;
        if !address.is_empty() && port_of(address) != Some(port) {
            let about = [("address", address), ("port", &port.to_string())];
            part.check(Check::of(
                false,
                "model_address",
                "model_address_fix",
                &about,
            ));
        }
    }
    let normal = Strata::of(&known.values, Mode::Normal);
    part.checks.extend(served(known, &normal));
    let coding = &known.strata.coding_run_config;
    if known.strata.mode == Role::Local && !matches!(coding.as_str(), "" | ".") {
        let coding = Strata::of(&known.values, Mode::Coding);
        let (usual, own) = ("jarvisctl setup", say("coding_setup", &[]));
        for check in served(known, &coding) {
            let what = say("coding", &[("what", &check.what)]);
            let fix = check.fix.replace(usual, &own);
            part.check(Check::new(check.ok, what, fix));
        }
        if let Err(why) = strata_profile(&coding, &known.place) {
            part.check(Check::new(false, say("coding_profile", &[]), why.0));
        }
    }
    part
}

/// The port of an address with a host, as in `http://name.example:1/v1`.
fn port_of(address: &str) -> Option<u64> {
    let (_, rest) = address.split_once("://")?;
    let place = rest.split(['/', '?', '#']).next()?;
    place.rsplit_once(':')?.1.parse().ok()
}

/// The checks of one run config.
fn served(known: &Known, strata: &Strata) -> Vec<Check> {
    let run = match read_run_config(strata) {
        Ok(run) => run,
        Err(why) => {
            let what = say("run_config", &[("path", &strata.run_config)]);
            return vec![Check::new(false, what, why.0)];
        }
    };
    let model = run.model().unwrap_or_else(|| ".".into());
    let mut others = run.missing_files();
    others.retain(|file| *file != model);
    let files = [("files", &*others.join(", "))];
    let what = match others.is_empty() {
        true => "named_files",
        false => "named_files_missing",
    };
    let there = Path::new(&model).is_file();
    let mut checks = vec![
        Check::of(there, "model", "model_fix", &[("path", &model)]),
        Check::of(others.is_empty(), what, "named_files_fix", &files),
    ];
    if strata.learn_experts && run.expert_profile().is_some() {
        let file = expert_file(known, &run);
        let usable = fs::metadata(&file).is_ok_and(|found| found.is_file() && found.len() > 0);
        let about = [("path", &*file)];
        checks.push(Check::of(usable, "expert_profile", "setup", &about));
    }
    if strata.mode == Role::Local && run.fills_the_card() && strata.vram_reserve_mib == 0 {
        checks.push(Check::of(false, "vram", "vram_fix", &[]));
    }
    checks
}

/// Where the engine keeps what it learned about the experts of this model.
fn expert_file(known: &Known, run: &RunConfig) -> String {
    let plain = |letter: char| letter.is_ascii_alphanumeric() || "._-".contains(letter);
    let name = run.name();
    let name = name
        .chars()
        .map(|letter| if plain(letter) { letter } else { '_' });
    let name = match name.collect::<String>() {
        name if name.is_empty() => "model".to_owned(),
        name => name,
    };
    format!("{}/strata-expert-profile-{name}.bin", known.place.state)
}

/// The state of the server of this computer. Asking never loads the model.
pub fn here(known: &Known, wants: Wants) -> Part {
    let state = waited(known, wants, Server::state);
    let is_well = state.as_ref().is_some_and(|state| state != "failed");
    let shown = state.unwrap_or_else(|| say("server_gone", &[]));
    let shown: String = shown.chars().take(STATE).collect();
    Check::of(is_well, "server", "server_fix", &[("state", &shown)]).into()
}

/// What the server tells, which may have to start first.
fn waited<T>(known: &Known, wants: Wants, asked: impl Fn(&Server) -> Option<T>) -> Option<T> {
    let server = Server::of(&known.values, &known.strata, &known.place);
    let most = if wants.wait { STARTS } else { Duration::ZERO };
    status::waited(most, AGAIN, || asked(&server))
}

/// The server on another computer, or the one here that others use.
pub fn of_others(known: &Known, wants: Wants) -> Part {
    if wants.wait {
        waited(known, wants, Server::state);
    }
    let looked = Server::of(&known.values, &known.strata, &known.place).look();
    let fix = match known.strata.mode {
        Role::Remote if is_this_computer(&known.strata.far_host()) => {
            let port = port_of(&known.strata.url).unwrap_or(80).to_string();
            let fix = say("remote_fix", &[]);
            say("tunnel_fix", &[("fix", &fix), ("port", &port)])
        }
        Role::Remote => say("remote_fix", &[]),
        Role::Local | Role::Backend => say("backend_fix", &[]),
    };
    Check::new(looked.is_well(), looked.line(), fix).into()
}

/// Whether the model fits beside what runs now, and how Jarvis has the server work.
pub fn notes(known: &Known, wants: Wants) -> Part {
    let mut part = Part::default();
    room(known, wants, &mut part);
    locked(known, &mut part);
    if known.strata.mode == Role::Local {
        greedy(known, &mut part);
        for (mode, name) in [(Mode::Normal, "normal_mode"), (Mode::Coding, "coding_mode")] {
            let Some(efforts) = efforts::of(&Strata::of(&known.values, mode)) else {
                continue;
            };
            let [low, medium, high] = efforts.sent();
            let words = efforts.0.join(", ");
            let mode = say(name, &[]);
            let about = [
                ("mode", &*mode),
                ("words", &words),
                ("low", low),
                ("medium", medium),
                ("high", high),
            ];
            part.note("efforts", &about);
        }
        cache(&known.strata, &mut part);
    }
    part
}

fn room(known: &Known, wants: Wants, part: &mut Part) {
    let mode = match known.strata.mode {
        Role::Local => mode::current(&known.place),
        _ => Mode::Normal,
    };
    let verdict = memory::check(&Strata::of(&known.values, mode), &known.place);
    if verdict.need.is_none() || verdict.available.is_none() {
        return;
    }
    let figures = verdict.summary();
    let about = [("figures", &*figures)];
    // An update is not undone because a game is running.
    if wants.essential && verdict.short() && known.strata.mode == Role::Local {
        part.note("memory_note", &about);
    } else {
        part.check(Check::of(!verdict.short(), "memory", "memory_fix", &about));
    }
}

/// Notes a model that the limit of the user's services keeps out of locked memory.
fn locked(known: &Known, part: &mut Part) {
    let user = format!("user@{}.service", rustix::process::getuid().as_raw());
    let mut command = known.program("systemctl");
    command.args(["show", &user, "-p", "LimitMEMLOCK", "--value"]);
    let ran = Ran::of(&mut command, LIMIT).ok().filter(Ran::succeeded);
    let limit = ran.map(|ran| ran.text()).unwrap_or_default();
    if matches!(&*limit, "" | "infinity") {
        return;
    }
    let most = limit.parse::<u64>().unwrap_or(0);
    let coding = say("in_coding", &[]);
    for (mode, place) in [(Mode::Normal, ""), (Mode::Coding, &*coding)] {
        let strata = Strata::of(&known.values, mode);
        let model = read_run_config(&strata).ok().and_then(|run| run.model());
        let size = model.and_then(|model| fs::metadata(model).ok());
        if strata.keep_in_ram && size.is_none_or(|size| size.len() > most) {
            return part.note("not_locked", &[("where", place), ("limit", &limit)]);
        }
    }
}

/// Warns of a mode whose requests are decoded greedily, which can repeat itself without an end.
///
/// An older Strata fills in the sampling of the model's card only for a request that asks for some.
/// One that asks for none stays greedy while the engine drafts, unless the run config says more.
fn greedy(known: &Known, part: &mut Part) {
    let control = control_in_use(&known.strata);
    if control.is_some_and(|name| version_key(&name) >= version_key(&KNOWS.samples_with_mtp)) {
        return;
    }
    for (mode, name, section, key) in [
        (Mode::Normal, "normal_mode", "model", "temperature"),
        (Mode::Normal, "normal_mode", "model", "thinking_temperature"),
        (Mode::Coding, "coding_mode", "coding", "temperature"),
    ] {
        let own = &known.values[section][key];
        let sent = match mode {
            Mode::Coding if own.is_null() => &known.values["model"]["temperature"],
            _ => own,
        };
        if !(sent.is_null() || sent == "model") {
            continue;
        }
        let Ok(run) = read_run_config(&Strata::of(&known.values, mode)) else {
            continue; // its own check says what is wrong with it
        };
        let sampling = run.data.get("sampling").is_some_and(holds);
        if sampling || !run.args.iter().any(|arg| arg == "--mtp") {
            continue;
        }
        let (mode, key) = (say(name, &[]), format!("{section}.{key}"));
        part.note(
            "greedy",
            &[("mode", &mode), ("path", &run.path), ("key", &key)],
        );
    }
}

/// How much is kept of the conversations between two requests.
fn cache(strata: &Strata, part: &mut Part) {
    let sized = |size: u64, name: &str, with: &str, own: &str| match size {
        0 => own.to_owned(),
        size => say(with, &[(name, &size.to_string())]),
    };
    let own = |name| say(name, &[]);
    let budget = strata.conversation_cache_mib;
    let budget = sized(budget, "mib", "cache_size", &own("cache_size_own"));
    let slots = strata.conversation_cache_slots;
    let slots = sized(slots, "slots", "cache_slots", &own("cache_slots_own"));
    let shortest = strata.conversation_cache_min_tokens;
    let shortest = sized(shortest, "tokens", "cache_shortest", "");
    let about = [
        ("budget", &*budget),
        ("slots", &slots),
        ("shortest", &shortest),
    ];
    part.note("cache", &about);
}

/// What a Jarvis should know whose model runs on another computer.
pub fn far(known: &Known, wants: Wants) -> Part {
    let mut part = Part::default();
    let url = &known.strata.url;
    if url.starts_with("http://") && !is_this_computer(&known.strata.far_host()) {
        part.note("in_clear", &[]);
    }
    let left = || matches!(&*known.unit(STRATA), "active" | "activating");
    if !wants.no_service && left() {
        part.note("server_left", &[("unit", STRATA)]);
    }
    part
}
