//! The systemd user units Jarvis runs under.
//!
//! Their lines are in `contracts/services.json`. This is why they are as they are:
//!
//! - Left out of the hardening on purpose: `RestrictNamespaces` (the helper for Azure's wake word
//!   runs under `unshare --map-current-user --net`), `MemoryDenyWriteExecute` (ONNX Runtime and
//!   Strata may make code as they run), `ProtectHome` and `ProtectSystem` (settings, state and
//!   models lie under home and on other disks), `PrivateNetwork` and `IPAddressDeny` (Spotify,
//!   weather and web pages), and `RestrictRealtime` (not shown to be safe for `pw-record` and
//!   `pw-play`).
//! - The voice service also goes without `ProtectKernelModules` and `ProtectKernelLogs`: in a user
//!   unit they put it and all it starts, Spotify too, into a user namespace. And without
//!   `UMask=0077`: a file made for the user keeps the rights it asks for.
//! - Only units without a model engine take `SystemCallArchitectures=native`. What runs on the card
//!   is not shown to keep to it.
//! - `CPUWeight` is half of the default, so a game beside Jarvis gets the processor.
//! - A unit that fails five times in 15 minutes stays failed until `jarvisctl start`. For the model
//!   server each round would read the model again. The speech process restarts for as long as it
//!   takes, because the others go on without it.
//! - `LimitMEMLOCK` and `MemorySwapMax` keep the model in RAM. A user unit gets no more than its
//!   manager's hard limit, 8 MiB unless raised (`docs/configuration.md`), and starts with that.
//! - The model server is in `background.slice`. Loading locks tens of GiB, which counted as memory
//!   pressure of the apps in `app.slice`, so systemd-oomd killed one of those.
//! - `ExecStartPre` removes the ready file: a server that was killed leaves it, and `strata serve`
//!   does not start beside one.
//! - Exit 2 of `jarvisctl` means that setup is missing, which no restart mends.

use std::{collections::HashMap, env, fs, os::unix::fs::PermissionsExt as _, path::Path};

use jarvis_settings::words::{has_control, quoted};

use crate::{
    NotWritten, Refused,
    contract::{CONTRACT, filled, refused},
    files,
    place::Place,
    python::trouble,
    runconfig::read_run_config,
    strata::{Role, Strata, set},
};

pub const STRATA: &str = "jarvis-strata.service";
pub const JARVIS: &str = "jarvis.service";
/// Wherever Jarvis listens or serves its web chat.
pub const SPEECH: &str = "jarvis-speech.service";
/// They update Jarvis each day while nobody uses it.
pub const UPDATE_TIMER: &str = "jarvis-update.timer";
pub const UPDATE_JOB: &str = "jarvis-update.service";
/// What tells an update that the job makes it, with `1`.
pub const UPDATE_BY_TIMER: &str = "JARVIS_UPDATE_TIMER";
/// What tells the job's update where `uv` is.
pub const UPDATE_UV: &str = "JARVIS_UPDATE_UV";
/// Written by whoever serves the web chat, not here.
pub const WEBCHAT: &str = "jarvis-webchat.service";

const GIB: u64 = 1 << 30;

/// Takes `value` if it can stand in a line of a unit: a new line in it would add another setting,
/// and a backslash at its end would join the next one to it.
fn checked<'a>(value: &'a str, what: &str) -> Result<&'a str, Refused> {
    let wrong = if has_control(value) {
        "control"
    } else if value.ends_with('\\') {
        "backslash"
    } else {
        return Ok(value);
    };
    Err(refused(wrong, &[("what", what)]))
}

/// `text` in double quotes if systemd would take it apart without.
fn as_one(text: String) -> String {
    let special = |letter: char| letter.is_whitespace() || "\"'\\;".contains(letter);
    if text.contains(special) {
        let text = text.replace('\\', "\\\\").replace('"', "\\\"");
        return format!("\"{text}\"");
    }
    text
}

/// `value` as one word of a command (systemd.service(5), "Command lines"), with nothing in it that
/// systemd would fill in. `what` names it in an error.
///
/// # Errors
///
/// It cannot stand in a unit.
pub fn exec_word(value: &str, what: &str) -> Result<String, Refused> {
    let word = checked(value, what)?.replace('%', "%%").replace('$', "$$");
    Ok(if word.is_empty() {
        "\"\"".into()
    } else {
        as_one(word)
    })
}

/// `value` as the program a command begins with. Only a whole path is taken: systemd reads `-`,
/// `@`, `+`, `!` or `:` in front of a program as a change of how it runs.
///
/// # Errors
///
/// It is no whole path or cannot stand in a unit.
pub fn exec_program(value: &str, what: &str) -> Result<String, Refused> {
    if !value.starts_with('/') {
        let about = [("what", what), ("value", &quoted(value))];
        return Err(refused("not_absolute", &about));
    }
    exec_word(value, what)
}

/// The line that gives a unit's program an environment variable.
///
/// # Errors
///
/// The value cannot stand in a unit.
pub fn environment_line(name: &str, value: &str) -> Result<String, Refused> {
    let value = checked(value, name)?.replace('%', "%%");
    Ok(format!("Environment={}", as_one(format!("{name}={value}"))))
}

/// A setting that is a path or a size: the rest of its line, so it needs no quotes.
fn rest_of_line(value: &str, what: &str) -> Result<String, Refused> {
    Ok(checked(value, what)?.replace('%', "%%"))
}

/// The `MemoryMax` that belongs to a `MemoryHigh` such as `40G`: a tenth more, in the largest
/// unit that holds it exactly.
///
/// # Errors
///
/// It is not a number with an optional `K`, `M`, `G` or `T`.
pub fn memory_limit(high: &str) -> Result<String, Refused> {
    const UNITS: [(&str, u32); 4] = [("T", 40), ("G", 30), ("M", 20), ("K", 10)];
    let unit = UNITS.iter().find(|(unit, _)| high.ends_with(unit));
    let (number, power) = unit.map_or((high, 0), |(unit, power)| {
        (&high[..high.len() - unit.len()], *power)
    });
    let digits = !number.is_empty() && number.bytes().all(|byte| byte.is_ascii_digit());
    let amount = number.parse::<u64>().ok().filter(|_| digits);
    let Some(amount) = amount else {
        return Err(refused("not_a_size", &[("value", &quoted(high))]));
    };
    let bytes = u128::from(amount) << power;
    let limit = (bytes * CONTRACT.memory_max_percent).div_ceil(100);
    let exact = |(_, power): &&(&str, u32)| limit != 0 && limit.trailing_zeros() >= *power;
    Ok(match UNITS.iter().find(exact) {
        Some((unit, power)) => format!("{}{unit}", limit >> power),
        None => limit.to_string(),
    })
}

/// The unit `name` of the contract. A line that is only `{name}` stands for a block of lines, one
/// of `blocks` or else the contract's.
fn unit(name: &str, blocks: &[(&str, Vec<String>)], values: &[(&str, &str)]) -> String {
    let given: HashMap<_, _> = blocks.iter().map(|(name, lines)| (*name, lines)).collect();
    let block = |line: &str| {
        let name = line.strip_prefix('{')?.strip_suffix('}')?;
        given.get(name).copied().or(CONTRACT.blocks.get(name))
    };
    let mut whole = String::new();
    for line in &CONTRACT.units[name] {
        match block(line) {
            Some(lines) => lines.iter().for_each(|line| {
                whole.push_str(line);
                whole.push('\n');
            }),
            None => {
                whole.push_str(&filled(line, values));
                whole.push('\n');
            }
        }
    }
    whole
}

/// Tells the units where the user's folders are, so that they and a terminal use the same ones.
fn folders(place: &Place) -> Result<Vec<String>, Refused> {
    Ok(vec![
        environment_line("XDG_CONFIG_HOME", &place.config_home)?,
        environment_line("XDG_DATA_HOME", &place.data_home)?,
        environment_line("XDG_STATE_HOME", &place.state_home)?,
    ])
}

fn jarvisctl(place: &Place) -> Result<String, Refused> {
    exec_program(&place.jarvisctl(), "jarvisctl executable")
}

/// The `strata` command: that of Strata's own terminal, else the first in `PATH`.
pub fn strata_program(strata: &Strata, place: &Place) -> String {
    let own = format!("{}/terminal/current/bin/strata", strata.home);
    if Path::new(&own).exists() {
        return own;
    }
    let runs = |path: &Path| {
        let found = fs::metadata(path);
        found.is_ok_and(|found| found.is_file() && found.permissions().mode() & 0o111 != 0)
    };
    let mut found = env::split_paths(&place.search).map(|folder| folder.join("strata"));
    let found = found.find(|path| runs(path));
    let found = found.and_then(|path| path.to_str().map(str::to_owned));
    found.unwrap_or(own)
}

/// The text of `jarvis-strata.service`.
///
/// # Errors
///
/// The model runs on another computer, its run config cannot be used, or a value cannot stand in a
/// unit.
pub fn strata_unit(strata: &Strata, place: &Place) -> Result<String, Refused> {
    if strata.mode == Role::Remote {
        return Err(refused("no_unit", &[]));
    }
    let model = match set(&strata.run_config) {
        Some(_) => read_run_config(strata)?.model(),
        None => None,
    };
    let condition = match model {
        Some(model) => vec![format!(
            "ConditionPathExists={}",
            rest_of_line(&model, "model file")?
        )],
        None => vec![],
    };
    let program = exec_program(&strata_program(strata, place), "strata executable")?;
    let profile = exec_word(&place.profile_file(), "profile file")?;
    let memory = rest_of_line(&strata.memory_max, "memory_max")?;
    let desktop = strata.mode == Role::Local;
    let mut blocks = vec![
        ("condition", condition),
        (
            "folders",
            vec![
                environment_line("STRATA_DATA_DIR", &strata.home)?,
                environment_line("XDG_DATA_HOME", &strata.components_parent)?,
            ],
        ),
    ];
    if !desktop {
        blocks.push(("session", vec![]));
    }
    if !strata.keep_in_ram {
        blocks.push(("keep_in_ram", vec![]));
    }
    let only_if_short = &CONTRACT.memory_check.only_if_short;
    let values = [
        ("strata", program),
        ("profile", profile),
        ("ready", exec_word(&place.ready_file(), "ready file")?),
        (
            "only_if_short",
            exec_word(only_if_short, "memory check wrapper")?,
        ),
        ("python", exec_program(&place.python, "python executable")?),
        ("config", exec_word(&place.settings_file(), "config file")?),
        ("memory_max", memory_limit(&memory)?),
        ("memory_high", memory),
        (
            "key_file",
            rest_of_line(&strata.key_file(place), "key file")?,
        ),
        (
            "target",
            if desktop {
                "graphical-session.target"
            } else {
                "default.target"
            }
            .into(),
        ),
    ];
    let values: Vec<_> = values
        .iter()
        .map(|(name, value)| (*name, value.as_str()))
        .collect();
    Ok(unit(STRATA, &blocks, &values))
}

/// The text of `jarvis.service`, the voice service.
///
/// With `pinned` bytes of a speech model held in memory (`audio.transcribe_pin`) it may lock
/// memory, and gets as much more of it.
///
/// # Errors
///
/// A path cannot stand in a unit.
pub fn jarvis_unit(place: &Place, remote: bool, pinned: u64) -> Result<String, Refused> {
    let mut blocks = vec![
        ("folders", folders(place)?),
        (
            "wants_server",
            if remote {
                vec![]
            } else {
                vec![format!("Wants={STRATA}")]
            },
        ),
    ];
    if pinned == 0 {
        blocks.push(("pinned", vec![]));
    }
    let gib = CONTRACT.voice_memory_gib + pinned.div_ceil(GIB);
    let after_server = if remote {
        String::new()
    } else {
        format!(" {STRATA}")
    };
    let values = [
        ("jarvisctl", jarvisctl(place)?),
        ("after_server", after_server),
        ("memory_gib", gib.to_string()),
    ];
    let values: Vec<_> = values
        .iter()
        .map(|(name, value)| (*name, value.as_str()))
        .collect();
    Ok(unit(JARVIS, &blocks, &values))
}

/// The text of `jarvis-speech.service`.
///
/// The voice service and Jarvis Web each start it, and it ends with the last of them.
///
/// # Errors
///
/// A path cannot stand in a unit.
pub fn speech_unit(place: &Place) -> Result<String, Refused> {
    let blocks = [("folders", folders(place)?)];
    Ok(unit(SPEECH, &blocks, &[("jarvisctl", &jarvisctl(place)?)]))
}

/// The texts of the daily update's job and of its timer. The job names the `uv` to use, for the
/// `PATH` of a user unit may lack it.
///
/// # Errors
///
/// A path cannot stand in a unit.
pub fn update_units(place: &Place, checkout: &str, uv: &str) -> Result<[String; 2], Refused> {
    let program = exec_program(&format!("{checkout}/.venv/bin/jarvisctl"), "program")?;
    let uv = environment_line(UPDATE_UV, uv)?;
    let blocks = [("folders", folders(place)?)];
    let job = unit(UPDATE_JOB, &blocks, &[("jarvisctl", &program), ("uv", &uv)]);
    Ok([job, unit(UPDATE_TIMER, &[], &[])])
}

/// Whether the file at `path` describes itself as Jarvis's `unit` does, and did in every version.
pub(crate) fn is_ours(path: &str, unit: &str) -> bool {
    let mut lines = CONTRACT.units[unit].iter();
    let about = lines.find(|line| line.starts_with("Description="));
    let text = fs::read_to_string(path);
    about.is_some_and(|about| text.is_ok_and(|text| text.contains(about)))
}

/// Refuses when one of these units is there and somebody else wrote it.
///
/// # Errors
///
/// It names the file.
pub(crate) fn require_ours(place: &Place, units: &[&str]) -> Result<(), Refused> {
    for unit in units {
        let path = format!("{}/{unit}", place.unit_folder());
        if fs::symlink_metadata(&path).is_ok() && !is_ours(&path, unit) {
            return Err(refused("unit_of_user", &[("path", &path)]));
        }
    }
    Ok(())
}

/// Writes units by name and returns their files. All texts are made before the first is written, so
/// a value that is refused leaves the units there are alone.
///
/// # Errors
///
/// A file cannot be written, or one is there that somebody else wrote.
pub fn write(place: &Place, units: &[(&str, String)]) -> Result<Vec<String>, NotWritten> {
    let names: Vec<_> = units.iter().map(|(name, _)| *name).collect();
    require_ours(place, &names)?;
    let folder = place.unit_folder();
    let written = units.iter().map(|(name, text)| {
        let path = format!("{folder}/{name}");
        let written = files::write_if_changed(&path, text, files::OPEN);
        written.map_err(|error| NotWritten::File(Refused(trouble(&error, &path))))?;
        Ok(path)
    });
    written.collect()
}
