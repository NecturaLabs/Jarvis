//! The profile the model server is started with: the model's own run config, with Jarvis's limits.

use std::{fs, path::Path};

use jarvis_program::{
    log::{Event, Level},
    pyjson,
};
use serde_json::{Map, Value, json};

use crate::{
    NotWritten, Refused,
    contract::{CONTRACT, refused},
    engine::reader,
    files,
    place::Place,
    python::{general, holds, text_of, trouble},
    runconfig::{RunConfig, read_run_config},
    strata::{Role, Strata},
};

/// Sets `flag` to `value`, in the place of its old value or behind all others.
fn give(args: &mut Vec<String>, flag: &str, value: String) {
    match args.iter().position(|arg| arg == flag) {
        Some(at) if at + 1 < args.len() => args[at + 1] = value,
        Some(_) => args.push(value),
        None => args.extend([flag.to_owned(), value]),
    }
}

/// Takes `flag` out, and its value if it has one.
fn take_out(args: &mut Vec<String>, flag: &str) {
    if let Some(at) = args.iter().position(|arg| arg == flag) {
        let valued = args.get(at + 1).is_some_and(|next| !next.starts_with("--"));
        args.drain(at..=at + usize::from(valued));
    }
}

/// Takes out what loads a speed projection: its options and every value behind each.
fn take_out_projection(args: &mut Vec<String>) {
    let mut dropping = false;
    args.retain(|arg| {
        if arg.starts_with("--") {
            dropping = CONTRACT.profile.projection_flags.contains(arg);
        }
        !dropping
    });
}

/// The engine's options with Jarvis's limits.
///
/// Each limit goes through the option that the model's engine takes, as Strata's setup wrote it.
/// An engine is either told how much of the experts to keep on the card (`expert_vram_gib`), or
/// fills the card and is told what to leave free (`vram_reserve_mib`).
fn tuned_args(strata: &Strata, run: &RunConfig, place: &Place) -> Result<Vec<String>, Refused> {
    if strata.mode == Role::Local && run.fills_the_card() && strata.vram_reserve_mib == 0 {
        return Err(refused("needs_a_reserve", &[]));
    }
    let mut args = run.args.clone();
    give(&mut args, "--max-context", strata.context.to_string());
    for flag in ["--expert-vram", "--vram-experts-gb"] {
        if args.iter().any(|arg| arg == flag) {
            give(&mut args, flag, general(strata.expert_vram_gib, 6));
        }
    }
    // The engine's own plan puts into RAM what the card does not hold.
    take_out(&mut args, "--ram-experts-gb");
    for (flag, setting) in &CONTRACT.profile.sizes {
        let size = strata.size(setting.as_str().unwrap_or_default());
        if size != 0 {
            give(&mut args, flag, size.to_string());
        }
    }
    if strata.resident_experts {
        if !run.fills_the_card() {
            return Err(refused("resident_needs_a_cache", &[("path", &run.path)]));
        }
        if !args.iter().any(|arg| arg == "--resident-experts") {
            args.push("--resident-experts".into());
        }
        if strata.min_free_ram_mib != 0 {
            #[expect(clippy::cast_precision_loss, reason = "at most a million")]
            let gib = strata.min_free_ram_mib as f64 / 1024.0;
            give(&mut args, "--ram-keep-gib", general(gib, 3));
        }
    }
    if learns_experts(strata, run) {
        let learned = learned_experts(run, place);
        give(&mut args, "--expert-profile", learned.clone());
        give(&mut args, "--expert-profile-save", learned);
    }
    if !strata.pictures || run.picture_reader().is_none() {
        take_out(&mut args, "--vision");
    }
    if !strata.speed_projection {
        take_out_projection(&mut args);
    }
    Ok(args)
}

/// The picture reader beside the engine, if there is one.
///
/// It runs only from the first picture until `vision_idle_s` without another. On the card, the
/// processor's reader stands by for when there is no room.
fn vision(strata: &Strata, run: &RunConfig, place: &Place) -> Result<Option<Value>, Refused> {
    let own = run.data.get("vision").and_then(Value::as_object);
    let Some(own) = own.filter(|_| strata.pictures) else {
        return Ok(None);
    };
    let known = &CONTRACT.profile;
    let cpu = reader(strata, own)?;
    let folder = cpu.strip_suffix(&known.reader).unwrap_or(&cpu);
    let gpu = format!("{folder}{}", known.gpu_reader);
    let on_card = strata.picture_reader == "gpu" && Path::new(&gpu).is_file();
    let threads = (place.processors / 2).clamp(1, known.most_reader_threads);
    let mut vision = own.clone();
    let set = json!({
        "exe": if on_card { &gpu } else { &cpu },
        "gpu": on_card,
        "threads": threads,
        "max_tokens": known.picture_tokens,
        "elastic": true,
        "elastic_idle_s": strata.vision_idle_s,
    });
    vision.extend(set.as_object().cloned().unwrap_or_default());
    if on_card {
        vision.insert("cpu_exe".into(), cpu.into());
    } else {
        vision.shift_remove("cpu_exe");
    }
    Ok(Some(vision.into()))
}

/// The most tokens of the model's window that one picture takes.
pub fn picture_tokens() -> u64 {
    CONTRACT.profile.picture_tokens
}

/// The run config that Jarvis serves: the model's own, with Jarvis's part on top. That is one
/// request at a time, a model loaded when it is asked for, a limit on thinking, and the limits on
/// context and memory.
///
/// # Errors
///
/// The run config cannot be used, a file it names is missing, or a setting does not fit the engine.
pub fn strata_profile(strata: &Strata, place: &Place) -> Result<Map<String, Value>, Refused> {
    let run = read_run_config(strata)?;
    let missing = run.missing_files();
    if !missing.is_empty() {
        let about = [("path", run.path.as_str()), ("files", &missing.join(", "))];
        return Err(refused("missing_files", &about));
    }
    let args = tuned_args(strata, &run, place)?;
    let launch = &CONTRACT.profile.launch_keys;
    let own = run.data.iter().filter(|(key, _)| !launch.contains(key));
    let mut profile: Map<_, _> = own.map(|(key, one)| (key.clone(), one.clone())).collect();
    let cwd = match run.data.get("cwd").filter(|cwd| holds(cwd)) {
        Some(cwd) => text_of(cwd),
        None => format!("{}/terminal/current", strata.home),
    };
    let ours = json!({
        "args": args,
        "args_written": args,
        "cwd": cwd,
        "log": place.strata_log(),
        "port": strata.port,
        "host": strata.listen,
        "open_browser": false,
        "parallel": 1,
        "lazy_load": true,
        "idle_unload_s": strata.idle_unload_s,
        "reasoning_budget_tokens": strata.reasoning_budget_tokens,
    });
    profile.extend(ours.as_object().cloned().unwrap_or_default());
    if !strata.effort_position.is_empty() {
        let position = strata.effort_position.as_str();
        profile.insert("effort_position".into(), position.into());
    }
    let mut by_hand = run.user_args();
    if !strata.speed_projection && !by_hand.is_empty() {
        take_out_projection(&mut by_hand);
        profile.insert("user_args".into(), by_hand.into());
    }
    if let Some(vision) = vision(strata, &run, place)? {
        profile.insert("vision".into(), vision);
    }
    Ok(profile)
}

/// Whether the engine learns which experts Jarvis's requests use. It needs something to start from.
fn learns_experts(strata: &Strata, run: &RunConfig) -> bool {
    strata.learn_experts && run.expert_profile().is_some()
}

/// Where the engine keeps what it learned. Each model has its own, so none starts from another's.
fn learned_experts(run: &RunConfig, place: &Place) -> String {
    let known = |letter: char| letter.is_ascii_alphanumeric() || "._-".contains(letter);
    let name = run.name();
    let name: String = name
        .chars()
        .map(|letter| if known(letter) { letter } else { '_' })
        .collect();
    let name = if name.is_empty() { "model" } else { &name };
    format!("{}/strata-expert-profile-{name}.bin", place.state)
}

/// What the learned expert profile is still to be started from, and its file. `None` when the
/// engine does not learn or has begun.
///
/// # Errors
///
/// The run config cannot be used, or what it starts from is not there.
pub fn due_expert_seed(
    strata: &Strata,
    place: &Place,
) -> Result<Option<(String, String)>, Refused> {
    let run = read_run_config(strata)?;
    let Some(seed) = run.expert_profile().filter(|_| strata.learn_experts) else {
        return Ok(None);
    };
    let learned = learned_experts(&run, place);
    if Path::new(&learned).is_file() {
        return Ok(None);
    }
    if !(seed.starts_with('/') && Path::new(&seed).is_file()) {
        return Err(refused("no_expert_profile", &[("seed", &seed)]));
    }
    Ok(Some((seed, learned)))
}

/// Starts the learned expert profile from a copy of the run config's, if that is due. With the
/// copy there, the server's profile stays the same once the engine has learned.
///
/// # Errors
///
/// As [`due_expert_seed`], or the copy cannot be made.
pub fn seed_expert_profile(strata: &Strata, place: &Place) -> Result<(), Refused> {
    let Some((seed, learned)) = due_expert_seed(strata, place)? else {
        return Ok(());
    };
    let read = fs::read(&seed).map_err(|error| trouble(&error, &seed));
    let copied = read.and_then(|data| {
        let written = files::write(&learned, &data, files::OPEN);
        written.map_err(|error| trouble(&error, &learned))
    });
    copied.map_err(|why| {
        let about = [
            ("learned", learned.as_str()),
            ("seed", &seed),
            ("why", &why),
        ];
        refused("expert_profile_not_started", &about)
    })
}

/// Writes the model server's profile and returns its file. The key is not in it.
///
/// # Errors
///
/// As [`strata_profile`] and [`seed_expert_profile`], or the file cannot be written.
pub fn write_strata_profile(strata: &Strata, place: &Place) -> Result<String, NotWritten> {
    let path = place.profile_file();
    let profile = strata_profile(strata, place)?;
    seed_expert_profile(strata, place)?;
    let text = pyjson::indented(&profile.into()) + "\n";
    let written = files::private_folder(Path::new(&place.config));
    let written = written.and_then(|()| files::write_if_changed(&path, &text, files::PRIVATE));
    written.map_err(|error| NotWritten::File(Refused(trouble(&error, &path))))?;
    make_log_private(place);
    Ok(path)
}

/// Makes the model's log private before the server writes to it. One that cannot be, such as a link
/// of the user's own, was in use before logs were private and stops nothing.
fn make_log_private(place: &Place) {
    let made = files::private_folder(Path::new(&place.state));
    if let Err(error) = made.and_then(|()| files::private_file(&place.strata_log())) {
        let said = "The model log could not be made private";
        Event::new(Level::Warning, "services.log_not_private", said)
            .error(format!("{:?}", error.kind()))
            .write();
    }
}
