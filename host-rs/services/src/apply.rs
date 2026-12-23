//! Moves the checkout to a new version while the services are down, and back if it fails.
//!
//! What ran before runs after, and nothing else: an update never starts what was stopped, the model
//! above all.

use std::{fs, io, os::unix::fs::PermissionsExt as _, path::PathBuf};

use crate::{
    builds,
    checkout::Checkout,
    contract::of_updates,
    files,
    lifecycle::changed_since,
    memory, mode,
    place::Place,
    ran::Ran,
    steps::{State, Steps, Trouble, failed},
    strata::{Role, Strata},
    systemd::{has_speech, moment, voice_job},
    unfinished::{Kept, Moves, Unfinished},
    units::{JARVIS, SPEECH, STRATA, WEBCHAT},
};

/// What the note calls the model server's profile. It calls each unit by its name.
const PROFILE: &str = "profile";

/// A file that Jarvis writes, as it was before the update.
struct Saved {
    path: String,
    held: Option<Vec<u8>>,
    /// Who could read it. The profile is for the user alone.
    rights: u32,
}

impl Saved {
    fn of(path: String) -> io::Result<Self> {
        let held = read(&path)?;
        let rights = match held {
            Some(_) => fs::metadata(&path)?.permissions().mode() & 0o777,
            None => files::PRIVATE,
        };
        Ok(Self { path, held, rights })
    }

    /// As the note of an update that was cut short has it, which may have changed the file since.
    fn as_kept(path: String, kept: Option<&Kept>) -> io::Result<Self> {
        let Some(kept) = kept else {
            return Self::of(path);
        };
        let (held, rights) = (kept.held()?, kept.rights & 0o777);
        Ok(Self { path, held, rights })
    }

    fn changed(&self) -> io::Result<bool> {
        Ok(read(&self.path)? != self.held)
    }

    /// Whether it was absent and is there now.
    fn is_new(&self) -> io::Result<bool> {
        Ok(self.held.is_none() && self.changed()?)
    }

    fn restore(&self) -> io::Result<()> {
        if !self.changed()? {
            return Ok(());
        }
        match &self.held {
            Some(held) => files::write(&self.path, held, self.rights),
            None => fs::remove_file(&self.path),
        }
    }
}

fn read(path: &str) -> io::Result<Option<Vec<u8>>> {
    match fs::read(path) {
        Ok(held) => Ok(Some(held)),
        Err(why) if why.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(why) => Err(why),
    }
}

/// One update, with all it takes to undo it.
pub struct Apply<'a> {
    checkout: &'a Checkout,
    root: PathBuf,
    before: &'a str,
    target: &'a str,
    uv: String,
    ran: &'a mut Ran,
    far: bool,
    profile: Saved,
    units: Vec<Saved>,
    /// The build of the Rust programs that the new version runs. `None` when it has none.
    programs: Option<&'a str>,
    /// The build of the old version, when it is another one.
    programs_before: Option<String>,
    started_voice: bool,
    /// Whether it goes on with an update that was cut short, so any part may be of either version.
    again: bool,
}

/// What an update moves the checkout from and to, and what the one before it left if that was cut
/// short.
#[derive(Clone, Copy)]
pub struct Way<'a> {
    pub before: &'a str,
    pub target: &'a str,
    pub left: Option<&'a Moves>,
}

impl<'a> Apply<'a> {
    /// Notes the services, the files and the programs as they are.
    pub fn new(
        steps: &mut Steps<'_>,
        checkout: &'a Checkout,
        way: Way<'a>,
        uv: String,
        far: bool,
        programs: Option<&'a str>,
        ran: &'a mut Ran,
    ) -> Result<Self, Trouble> {
        let root = checkout.root.clone();
        let place = steps.place;
        ran.note(steps, &root)?;
        let Way {
            before,
            target,
            left,
        } = way;
        let kept = |name: &str| left.and_then(|left| left.files.get(name));
        let unit = |name| Saved::as_kept(format!("{}/{name}", place.unit_folder()), kept(name));
        let changes = programs.is_some() && builds::in_use(&root).as_deref() != programs;
        let programs_before = match left.and_then(|left| left.programs_before.clone()) {
            None if changes => builds::save(&root)?,
            known => known,
        };
        Ok(Self {
            before,
            target,
            uv,
            // It may have started the new version's by then.
            started_voice: left.is_some() && ran.voice(),
            ran,
            far,
            profile: Saved::as_kept(place.profile_file(), kept(PROFILE))?,
            units: [STRATA, JARVIS, SPEECH]
                .into_iter()
                .map(unit)
                .collect::<Result<_, _>>()?,
            programs,
            programs_before,
            again: left.is_some(),
            checkout,
            root,
        })
    }

    /// Writes down what it takes to undo this, for the case that it is cut short.
    ///
    /// # Errors
    ///
    /// It cannot be written, and then nothing may be changed.
    pub fn write_down(&self, place: &Place) -> io::Result<()> {
        let files = [(PROFILE, &self.profile)].into_iter();
        let files = files.chain([STRATA, JARVIS, SPEECH].into_iter().zip(&self.units));
        let kept = |saved: &Saved| Kept::of(saved.held.as_deref(), saved.rights);
        let moves = Moves {
            before: self.before.to_owned(),
            target: self.target.to_owned(),
            programs_before: self.programs_before.clone(),
            files: files
                .map(|(name, saved)| (name.to_owned(), kept(saved)))
                .collect(),
        };
        Unfinished::new(&self.ran.names(), Some(moves)).write(place)
    }

    /// Installs the new version and sees that it works. An error leaves it to [`Apply::undo`].
    pub fn make(&mut self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        let root = &self.root.clone();
        if self.ran.voice() {
            steps.systemctl(root, &["stop", JARVIS])?;
        }
        let forward = ["merge", "--ff-only", "--no-overwrite-ignore", self.target];
        steps.change(root, &forward, "not_forwarded")?;
        if let Some(programs) = self.programs {
            builds::put_in_use(root, programs, self.programs_before.as_deref())?;
        }
        steps.sync(root, &self.uv)?;
        steps.updated(root, &["health"])?;
        // Strata's own update did not bring it back, or it failed since.
        let left_off = self.ran.server_is_down(steps, root);
        let reload =
            self.ran.server() && !left_off && self.server_is_older(steps)? && !no_room(steps);
        if self.units_changed()? || reload {
            steps.systemctl(root, &["daemon-reload"])?;
        }
        if left_off {
            self.start_server(steps)?;
        } else if reload {
            self.ran.server_is_started();
            steps.systemctl(root, &["restart", STRATA])?;
        }
        self.start_voice(steps)?;
        self.all_answer(steps)
    }

    /// Waits until those that ran answer. A model server on another computer is not waited for.
    fn all_answer(&mut self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        let mut args = vec!["ready"];
        args.extend((self.ran.server() && !self.far).then_some("strata"));
        args.extend(self.ran.voice().then_some("voice"));
        if args.len() > 1 {
            steps.updated(&self.root, &args)?;
        }
        self.ran.owe_nothing();
        Ok(())
    }

    fn units_changed(&self) -> io::Result<bool> {
        let changed = self.units.iter().map(Saved::changed);
        changed
            .collect::<Result<Vec<_>, _>>()
            .map(|all| all.contains(&true))
    }

    /// Whether what the model server is started with changed.
    fn server_changed(&self) -> io::Result<bool> {
        Ok(self.profile.changed()? || self.units[0].changed()?)
    }

    /// Whether the model server started before its files were written, now or earlier.
    fn server_is_older(&self, steps: &mut Steps<'_>) -> Result<bool, Trouble> {
        if self.server_changed()? {
            return Ok(true);
        }
        let args = [
            STRATA,
            "-p",
            "ActiveEnterTimestamp",
            "--timestamp=us+utc",
            "--value",
        ];
        let since = steps.shown(&self.root, &args)?;
        let since = since.as_deref().and_then(moment);
        Ok(since.is_some_and(|since| changed_since(steps.place, since)))
    }

    /// Starts the model server on the files it has now, also after it failed.
    fn start_server(&mut self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        self.ran.server_is_started();
        steps.clear_failed(&self.root, STRATA)?;
        steps.systemctl(&self.root, &["restart", STRATA])
    }

    /// A speech process that does not restart does not keep the voice service down.
    fn start_voice(&mut self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        let speech = match has_speech(steps.place) {
            // The web chat may keep it running with the code of before.
            true => self.restart_speech(steps),
            false => Ok(()),
        };
        if speech == Err(Trouble::Stopped) {
            return speech;
        }
        if self.ran.voice() {
            steps.reset_if_failed(&self.root, JARVIS)?;
            self.started_voice = true;
            let start = voice_job(steps.place, "start", self.ran.server());
            steps.systemctl(&self.root, &start)?;
        }
        speech
    }

    /// The voice service brings the speech process along, but not every web chat that runs did so yet.
    fn restart_speech(&self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        steps.systemctl(&self.root, &["try-restart", SPEECH])?;
        let is_for_web =
            !self.ran.voice() && steps.settled(&self.root, WEBCHAT) == Some(State::Active);
        match is_for_web {
            true => steps.systemctl(&self.root, &["start", SPEECH]),
            false => Ok(()),
        }
    }

    /// Brings back the old version and what ran, and leaves alone what somebody edited meanwhile.
    ///
    /// Python packages that cannot be brought back do not keep the services down: each is tried,
    /// and both failures are said. When the update ended before it changed anything in the checkout
    /// there is nothing to undo there, and an edit cannot keep the services down either.
    ///
    /// # Errors
    ///
    /// Something could not be put back.
    pub fn undo(&mut self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        if !self.again && self.unmoved(steps) {
            // Git may have broken off in the middle of it.
            let mixed = self.checkout.put_back(steps, self.before, self.target);
            return all_right([mixed.err(), self.services_back(steps).err()]);
        }
        if Checkout::installed(steps, &self.checkout.branch)? != *self.checkout {
            return Err(failed("remote_changed", &[]));
        }
        let head = self.checkout.clean_head(steps)?;
        if head != self.before && head != self.target {
            return Err(failed("head_changed", &[]));
        }
        if self.started_voice {
            steps.systemctl(&self.root, &["stop", JARVIS])?;
        }
        let mut wrong = [None, None];
        if head == self.target || self.again {
            steps.change(&self.root, &["reset", "--keep", self.before], "not_reset")?;
            wrong = [
                self.programs_back().err(),
                steps.sync(&self.root, &self.uv).err(),
            ];
        }
        let services = self.services_back(steps).err();
        all_right(wrong.into_iter().chain([services]))
    }

    /// Whether the checkout is where it was, and no file of a service was written.
    fn unmoved(&self, steps: &mut Steps<'_>) -> bool {
        let head = self.checkout.head(steps);
        let written = self.server_changed().and_then(|server| {
            let units = self.units_changed()?;
            Ok(server || units)
        });
        head.is_ok_and(|head| head == self.before) && written.is_ok_and(|written| !written)
    }

    /// The new programs stay on this computer, for the next try.
    fn programs_back(&self) -> Result<(), Trouble> {
        if let Some(before) = &self.programs_before {
            builds::put_in_use(&self.root, before, self.programs)?;
        }
        Ok(())
    }

    /// The model server is restarted without a look at the memory: it only reads back a model it
    /// held before the update. When it does not start, or a file cannot be put back, the voice
    /// service still starts.
    fn services_back(&mut self, steps: &mut Steps<'_>) -> Result<(), Trouble> {
        // One that cannot be read is not as it was.
        let units = self.units_changed().unwrap_or(true);
        let server = self.server_changed().unwrap_or(true);
        let mut wrong: Vec<Option<Trouble>> = Vec::new();
        if self.units[2].is_new().unwrap_or(false) {
            // Before its file goes, which names the units that want it. A link that stays leads
            // nowhere and does no harm.
            let _ = steps.systemctl(&self.root, &["disable", "--now", SPEECH]);
        }
        for saved in std::iter::once(&self.profile).chain(&self.units) {
            wrong.push(saved.restore().err().map(Trouble::from));
        }
        if units {
            steps.systemctl(&self.root, &["daemon-reload"])?;
        }
        let down = self.ran.server_is_down(steps, &self.root);
        let started = match down || (server && self.ran.server()) {
            true => self.start_server(steps),
            false => Ok(()),
        };
        self.start_voice(steps)?;
        wrong.push(started.err());
        all_right(wrong)?;
        self.all_answer(steps)
    }
}

/// What went wrong, all of it in one.
fn all_right(wrong: impl IntoIterator<Item = Option<Trouble>>) -> Result<(), Trouble> {
    let mut wrong: Vec<_> = wrong.into_iter().flatten().collect();
    match wrong.len() {
        0 => Ok(()),
        1 => Err(wrong.remove(0)),
        _ => {
            let wrong: Vec<_> = wrong.iter().map(ToString::to_string).collect();
            Err(Trouble::Failed(wrong.join("; ")))
        }
    }
}

/// Says why the model server is not restarted, if its model would not fit.
///
/// The server that runs keeps what it loaded. What it holds counts as free, for a restart gives it
/// back first. The files the update wrote reach it with the next `jarvisctl restart`. Without
/// settings that can be read nothing is refused.
fn no_room(steps: &mut Steps<'_>) -> bool {
    let Ok(settings) = steps.place.settings() else {
        return false;
    };
    let strata = Strata::of(&settings.values, mode::current(steps.place));
    if strata.mode != Role::Local {
        return false;
    }
    let verdict = memory::check(&strata, steps.place);
    if verdict.short() {
        (steps.audit)("ram_refused", verdict.event("update"));
        let why = verdict.why();
        steps
            .talk
            .warn(&of_updates("server_keeps", &[("why", &why)]));
    }
    verdict.short()
}
