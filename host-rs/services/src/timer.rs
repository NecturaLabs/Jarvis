//! `jarvisctl update --auto`: the user's timer that updates Jarvis each day while nobody uses it.

use std::{fs, io, path::Path};

use serde_json::{Map, Value};

use crate::{
    checkout::Checkout,
    contract::{of_updates, said},
    files,
    place::Place,
    python::trouble,
    record::{self, Record},
    saving::NotSaved,
    steps::{Steps, Trouble, uv},
    units::{UPDATE_JOB as JOB, UPDATE_TIMER as TIMER, require_ours, update_units},
};

/// Turns the daily update on or off.
///
/// # Errors
///
/// The checkout cannot be updated by itself, systemd refuses, or a file cannot be written.
pub fn set(steps: &mut Steps<'_>, settings: &Map<String, Value>, on: bool) -> Result<(), Trouble> {
    let place = steps.place;
    let file = |name: &str| format!("{}/{name}", place.unit_folder());
    let (timer, job) = (file(TIMER), file(JOB));
    let update = settings.get("update");
    let of_update = |name: &str| update.and_then(|update| update.get(name));
    if on {
        let branch = of_update("branch").and_then(Value::as_str);
        let root = Checkout::installed(steps, branch.unwrap_or_default())?.root;
        require_ours(place, &[JOB, TIMER])?;
        let [job_text, timer_text] = update_units(place, &root.to_string_lossy(), &uv(place)?)?;
        files::write(&job, job_text.as_bytes(), files::OPEN)?;
        files::write(&timer, timer_text.as_bytes(), files::OPEN)?;
        let made = Record {
            units: vec![TIMER.into(), JOB.into()],
            ..Record::default()
        };
        recorded(steps, record::add(place, made));
        steps.systemctl(&root, &["daemon-reload"])?;
        steps.systemctl(&root, &["enable", "--now", TIMER])?;
    } else {
        let there = |path: &String| Path::new(path).exists();
        if there(&timer) || there(&job) || of_update("auto") == Some(&true.into()) {
            require_ours(place, &[JOB, TIMER])?;
            let home = place.folders.home.clone();
            if there(&timer) {
                steps.systemctl(&home, &["disable", "--now", TIMER])?;
            }
            for path in [&timer, &job] {
                match fs::remove_file(path) {
                    Err(why) if why.kind() != io::ErrorKind::NotFound => return Err(why.into()),
                    _ => {}
                }
            }
            for unit in [TIMER, JOB] {
                recorded(steps, record::drop_unit(place, unit));
            }
            steps.systemctl(&home, &["daemon-reload"])?;
        }
    }
    save(place, on)
}

/// Writes the timer's job anew when an older Jarvis wrote it. It holds for a job that runs, too.
///
/// `named` is the `uv` that the job names already.
///
/// # Errors
///
/// The user stopped the update. When the job cannot be written, that is said and the update goes on.
pub fn renew(
    steps: &mut Steps<'_>,
    settings: &Map<String, Value>,
    named: Option<&str>,
) -> Result<(), Trouble> {
    let place = steps.place;
    let job = format!("{}/{JOB}", place.unit_folder());
    if !Path::new(&job).exists() {
        return Ok(());
    }
    let mut renew = || -> Result<(), Trouble> {
        let update = settings.get("update");
        let branch = update.and_then(|update| update.get("branch")?.as_str());
        let root = Checkout::installed(steps, branch.unwrap_or_default())?.root;
        let uv = named.map_or_else(|| uv(place), |uv| Ok(uv.to_owned()))?;
        let [text, _] = update_units(place, &root.to_string_lossy(), &uv)?;
        if fs::read(&job)? != text.as_bytes() {
            require_ours(place, &[JOB])?;
            files::write(&job, text.as_bytes(), files::OPEN)?;
            steps.systemctl(&root, &["daemon-reload"])?;
        }
        Ok(())
    };
    match renew() {
        Err(Trouble::Stopped) => Err(Trouble::Stopped),
        Err(why) => {
            let about = [("unit", JOB), ("why", &*why.to_string())];
            steps.talk.warn(&of_updates("job_not_renewed", &about));
            Ok(())
        }
        Ok(()) => Ok(()),
    }
}

/// The record of the install only helps an uninstall, so an update goes on without it.
fn recorded(steps: &mut Steps<'_>, written: io::Result<()>) {
    if let Err(why) = written {
        let about = [("why", trouble(&why, &record::file(steps.place)))];
        steps.talk.warn(&said("record_not_updated", &about));
    }
}

fn save(place: &Place, on: bool) -> Result<(), Trouble> {
    place
        .save(&[(&["update", "auto"], on.into())])
        .map_err(|why| match why {
            NotSaved::Refused(why) => why.into(),
            NotSaved::File(why) => Trouble::from(why),
        })
}
