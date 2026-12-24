//! `jarvisctl update`: says what a newer Jarvis brings, and installs it with `--apply`.

use rustix::fs::{FlockOperation, flock};
use serde_json::{Map, Value};
use std::path::Path;

use crate::{
    apply::{Apply, Way},
    builds::{self, Supply, Wanted},
    checkout::{Checkout, root, start_of},
    contract::of_updates,
    files, mode, newer,
    place::Place,
    plugins,
    python::reason,
    ran::Ran,
    runner::Runner,
    steps::{State, Steps, Trouble, failed, uv},
    strata::{Mode, Role, Strata},
    strataupdate::{self, Installed, Versions},
    timer,
    unfinished::{self, Moves, Unfinished},
    units::{STRATA, UPDATE_TIMER},
    ways::{Call, Ended, Ways},
};

/// The exit code of an update that waits: another is made, or a request is answered.
pub const BUSY: i32 = 75;
/// The exit code of an update that the user stopped.
pub const INTERRUPTED: i32 = 130;

/// What `jarvisctl update` was asked for.
#[derive(Clone, Debug, Default)]
pub struct Asked {
    pub apply: bool,
    /// Turns the daily update on or off, and does nothing else.
    pub auto: Option<bool>,
    /// Whether the timer asks, and not the user.
    pub by_timer: bool,
    /// The `uv` that the timer's job names. Its own `PATH` may lack it.
    pub uv: Option<String>,
}

impl Asked {
    /// The `uv` of the timer's job, for an update that it makes.
    fn job_uv(&self) -> Option<&str> {
        self.uv.as_deref().filter(|_| self.by_timer)
    }
}

/// Runs the command and returns its exit code.
pub fn run(steps: &mut Steps<'_>, asked: &Asked) -> i32 {
    match alone(steps.place).and_then(|_held| command(steps, asked)) {
        Ok(code) => code,
        Err(Trouble::Busy(why)) => {
            if !steps.quiet {
                steps.talk.warn(&why);
            }
            steps.note("update", &[("result", "busy")]);
            BUSY
        }
        Err(Trouble::Failed(why)) => {
            steps.talk.warn(&why);
            steps.note("update", &[("result", "refused")]);
            1
        }
        Err(Trouble::NotRunning(why)) => {
            steps.talk.warn(&why);
            steps.note("update", &[("result", "not running"), ("error", &why)]);
            1
        }
        Err(Trouble::Stopped) => {
            steps.talk.warn(&of_updates("stopped", &[]));
            steps.note("update", &[("result", "stopped")]);
            INTERRUPTED
        }
    }
}

/// `install.sh --programs`, for as far as a program can do it: a whole build that is kept beside a
/// damaged one gets the published programs of the commit `root` is at. Building them is left to
/// `install.sh`. Returns the exit code.
pub fn repair(place: &Place, root: &Path) -> i32 {
    let made = alone(place).and_then(|_held| {
        let mut ways = Alone(Runner::new(place)?);
        let mut wanted = Wanted::new(place);
        wanted.compiles = false;
        builds::repair(root, &wanted, &mut ways).map_err(Trouble::from)
    });
    let Err(why) = made else {
        return 0;
    };
    eprintln!("jarvis: {why}");
    match why {
        Trouble::Busy(_) => BUSY,
        _ => 1,
    }
}

/// Gets the Rust programs of `root` when one is damaged or not built from the sources it has, and
/// returns whether they are there then.
///
/// An update has them ready before it moves the checkout. This is for one that was pulled by hand.
pub fn has_programs(steps: &mut Steps<'_>, root: &Path) -> bool {
    match brought(steps, root) {
        Ok(false) => true,
        Ok(true) => {
            steps.say(&of_updates("programs_ready", &[]));
            steps.note("host-programs", &[("result", "ready")]);
            true
        }
        Err(why) => {
            steps.no_programs(&why.to_string());
            false
        }
    }
}

/// Brings the programs of the commit that `root` is at. Returns whether there was a need.
fn brought(steps: &mut Steps<'_>, root: &Path) -> Result<bool, Trouble> {
    if builds::is_current(root)? {
        builds::note_sums(root)?;
        return Ok(false);
    }
    let digest = Wanted::new(steps.place).obtain(root, "HEAD", steps);
    // Told to stop, it also fails.
    let digest = digest.map_err(|why| match steps.ways.stopped() {
        true => Trouble::Stopped,
        false => why.into(),
    })?;
    if let Some(digest) = digest {
        let before = builds::save(root)?;
        builds::put_in_use(root, &digest, before.as_deref())?;
    }
    match builds::is_current(root)? {
        true => Ok(true),
        false => Err(failed("programs_other", &[])),
    }
}

/// A repair has no more to it than the programs it runs and what it prints.
struct Alone<'a>(Runner<'a>);

impl Ways for Alone<'_> {
    fn run(&mut self, call: &Call<'_>) -> Result<Ended, String> {
        self.0.run(call)
    }
}

impl Supply for Alone<'_> {
    fn say(&mut self, line: &str) {
        println!("jarvis: {line}");
    }

    fn warn(&mut self, line: &str) {
        eprintln!("jarvis: {line}");
    }
}

/// Keeps every other update out.
pub(crate) fn alone(place: &Place) -> Result<std::fs::File, Trouble> {
    jarvis_system::folder::make(Path::new(&place.state))?;
    let file = files::lock_file(&format!("{}/update.lock", place.state))?;
    match flock(&file, FlockOperation::NonBlockingLockExclusive) {
        Ok(()) => Ok(file),
        Err(rustix::io::Errno::WOULDBLOCK) => Err(Trouble::Busy(of_updates("another_update", &[]))),
        Err(why) => Err(Trouble::Failed(why.to_string())),
    }
}

fn command(steps: &mut Steps<'_>, asked: &Asked) -> Result<i32, Trouble> {
    let settings = steps.place.settings()?.values;
    let of_update = |name: &str| settings.get("update").and_then(|update| update.get(name));
    if let Some(on) = asked.auto {
        timer::set(steps, &settings, on)?;
        let what = if on { "on" } else { "off" };
        steps.note("update", &[("result", &format!("auto {what}"))]);
        steps.say(&of_updates("auto_set", &[("what", what)]));
        return Ok(0);
    }
    if asked.by_timer && of_update("auto") != Some(&true.into()) {
        steps.note("update", &[("result", "auto disabled")]);
        return Ok(0);
    }
    if asked.apply {
        timer::renew(steps, &settings, asked.job_uv())?;
    }
    let mut ran = Ran::default();
    let made = whole(steps, asked, &settings, &mut ran);
    let why = made.as_ref().err().map(ToString::to_string);
    let stopped = steps.ways.stopped();
    // Whatever ended the update, what it stopped is not left off.
    steps.undisturbed(|steps| ran.bring_back(steps, why.as_deref()))?;
    if asked.apply {
        unfinished::services_are_back(steps.place)?;
    }
    // A stop that came while the last try was made. An undo has told of an earlier one.
    if steps.ways.stopped() && (!stopped || matches!(made, Ok(0))) {
        return Err(Trouble::Stopped);
    }
    let code = made?;
    if asked.apply && code == 0 {
        // Also with nothing to fetch, for the user may have pulled by hand.
        let root = root(steps.place)?;
        return Ok(programs(steps, &root));
    }
    Ok(code)
}

/// Finishes what an update that was cut short left, and then makes this one.
fn whole(
    steps: &mut Steps<'_>,
    asked: &Asked,
    settings: &Map<String, Value>,
    ran: &mut Ran,
) -> Result<i32, Trouble> {
    if unfinished::is_there(steps.place) {
        if !asked.apply {
            steps.talk.warn(&of_updates("cut_short", &[]));
        } else if let code @ 1.. = finish(steps, asked, settings, ran)? {
            return Ok(code);
        }
    }
    both(steps, asked, settings, ran)
}

/// Finishes an update that was cut short, or goes back to the version before it, and returns the
/// exit code. Nothing is fetched for it, so it can be done without a network.
///
/// When the checkout is at neither of its commits or lacks one, somebody changed it. The environment, the programs
/// and the services are then brought to the commit it is at.
fn finish(
    steps: &mut Steps<'_>,
    asked: &Asked,
    settings: &Map<String, Value>,
    ran: &mut Ran,
) -> Result<i32, Trouble> {
    let left = unfinished::read(steps.place).unwrap_or_else(|why| {
        let about = [("why", &*reason(&why))];
        steps.talk.warn(&of_updates("note_unread", &about));
        Some(Unfinished::unknown())
    });
    let Some(left) = left else {
        return Ok(0);
    };
    steps.say(&of_updates("finishing", &[]));
    ran.go_by(&left);
    let Some(moves) = left.moves else {
        return Ok(0); // the services alone, which are brought back at the end
    };
    let checkout = Checkout::installed(steps, branch(settings))?;
    checkout.unlock(steps)?;
    let head = checkout.head(steps)?;
    let commits = [&moves.before, &moves.target];
    let mut is_known = true;
    for commit in commits {
        let asked = ["cat-file", "-e", &format!("{commit}^{{commit}}")];
        is_known = is_known && steps.git(&checkout.root, &asked)?.code == 0;
    }
    let is_at = |head: &String| is_known && commits.contains(&head);
    let other = commits.into_iter().rev().find(|commit| **commit != head);
    if let Some(other) = other.filter(|_| is_at(&head)) {
        checkout.put_back(steps, &head, other)?;
    }
    let head = checkout.clean_head(steps)?;
    let nothing = Moves::default();
    let way = match is_at(&head) {
        true => Way {
            before: &moves.before,
            target: &moves.target,
            left: Some(&moves),
        },
        false => Way {
            before: &head,
            target: &head,
            left: Some(&nothing),
        },
    };
    let uv = uv_of(steps, asked)?;
    let programs = programs_of(steps, &checkout, way.target);
    if programs == Err(Trouble::Stopped) {
        return Err(Trouble::Stopped);
    }
    let far = Strata::of(settings, Mode::Normal).mode == Role::Remote;
    apply(steps, &checkout, (&head, way), uv, far, programs, ran)
}

fn branch(settings: &Map<String, Value>) -> &str {
    let update = settings.get("update");
    let branch = update.and_then(|update| update.get("branch")?.as_str());
    branch.unwrap_or_default()
}

/// The `uv` of the timer's job, or the user's when that one is gone.
fn uv_of(steps: &Steps<'_>, asked: &Asked) -> Result<String, Trouble> {
    match asked.job_uv().filter(|uv| Path::new(uv).exists()) {
        Some(named) => Ok(named.to_owned()),
        None => uv(steps.place),
    }
}

/// Has the Rust programs of a commit ready, while the services still run.
fn programs_of(
    steps: &mut Steps<'_>,
    checkout: &Checkout,
    target: &str,
) -> Result<Option<String>, Trouble> {
    let wanted = Wanted::new(steps.place).obtain(&checkout.root, target, steps);
    wanted.map_err(|why| {
        if steps.ways.stopped() {
            return Trouble::Stopped;
        }
        let why = why.to_string();
        let about = [("result", "missing"), ("target", target), ("error", &why)];
        steps.note("host-programs", &about);
        failed("not_updated", &[("why", &why)])
    })
}

/// Updates the plugins, Strata and then Jarvis, or says what an update would bring.
fn both(
    steps: &mut Steps<'_>,
    asked: &Asked,
    settings: &Map<String, Value>,
    ran: &mut Ran,
) -> Result<i32, Trouble> {
    match asked.apply {
        true => {
            plugins::of_update(steps, settings)?;
            newer::bring(steps, settings, ran)?;
        }
        false if !steps.quiet => newer::show(steps, settings),
        false => {}
    }
    let far = Strata::of(settings, Mode::Normal).mode == Role::Remote;
    jarvis(steps, asked, branch(settings), far, ran)
}

/// Updates Jarvis itself, or says what an update would bring.
fn jarvis(
    steps: &mut Steps<'_>,
    asked: &Asked,
    branch: &str,
    far: bool,
    ran: &mut Ran,
) -> Result<i32, Trouble> {
    let checkout = Checkout::installed(steps, branch)?;
    let before = checkout.clean_head(steps)?;
    let target = checkout.fetch(steps)?;
    checkout.forward(steps, &before, &target)?;
    if before == target {
        // The checkout may have been brought here by hand, with an environment that stayed behind.
        let uv = uv_of(steps, asked)?;
        let about = [("commit", start_of(&before))];
        if steps.is_synced(&checkout.root, &uv)? {
            steps.say(&of_updates("up_to_date", &about));
            steps.note("update", &[("result", "up to date"), ("before", &before)]);
            return Ok(0);
        }
        let said = if asked.apply { "syncing" } else { "not_synced" };
        steps.say(&of_updates(said, &about));
    } else if !steps.quiet {
        checkout.describe(steps, &before, &target)?;
    }
    if !asked.apply {
        let about = [
            ("result", "available"),
            ("before", &before),
            ("target", &target),
        ];
        steps.note("update", &about);
        return Ok(0);
    }
    let programs = programs_of(steps, &checkout, &target)?;
    let uv = uv_of(steps, asked)?;
    let way = Way {
        before: &before,
        target: &target,
        left: None,
    };
    apply(steps, &checkout, (&before, way), uv, far, Ok(programs), ran)
}

/// Installs the new version while no request is answered, and goes back if that fails. `head` is
/// where the checkout has to be.
fn apply(
    steps: &mut Steps<'_>,
    checkout: &Checkout,
    (head, way): (&str, Way<'_>),
    uv: String,
    far: bool,
    programs: Result<Option<String>, Trouble>,
    ran: &mut Ran,
) -> Result<i32, Trouble> {
    let _quiet = mode::quiet(steps.place)?;
    if Checkout::installed(steps, &checkout.branch)? != *checkout
        || checkout.clean_head(steps)? != head
    {
        return Err(failed("checkout_changed", &[]));
    }
    let Way { before, target, .. } = way;
    let only_syncs = before == target && way.left.is_none();
    let (programs, without) = match programs {
        Ok(programs) => (programs, None),
        Err(why) => (None, Some(why)),
    };
    let programs = programs.as_deref();
    let mut update = Apply::new(steps, checkout, way, uv, far, programs, ran)?;
    update.write_down(steps.place)?;
    let commits = [("before", before), ("target", target)];
    let of = |result| [&[("result", result)], &commits[..]].concat();
    let made = without.map_or_else(|| update.make(steps), Err);
    let Err(why) = made else {
        steps.no_note();
        let about = [("before", start_of(before)), ("target", start_of(target))];
        let said = match before == target {
            true if only_syncs => "synced",
            true => "finished",
            false => "updated",
        };
        steps.talk.say(&of_updates(said, &about));
        steps.note("update", &of("applied"));
        return Ok(0);
    };
    let about = [("why", &*why.to_string())];
    steps.talk.warn(&of_updates("update_failed", &about));
    // A stop that was undone is no failure of the timer's job.
    let mut code = match why {
        Trouble::Stopped => INTERRUPTED,
        _ => 1,
    };
    match steps.undisturbed(|steps| update.undo(steps)) {
        Ok(()) => {
            steps.no_note();
            let about = [("commit", start_of(before))];
            let said = match only_syncs {
                true => "tried_again", // no commit to go back to
                false => "restored",
            };
            steps.talk.warn(&of_updates(said, &about));
            steps.note("update", &of("rolled back"));
        }
        Err(why) => {
            code = 1;
            let missing = steps.undisturbed(|steps| ran.missing(steps, &checkout.root));
            ran.owe_nothing(); // said here, and not tried once more
            let why = missing.map_or_else(|| why.to_string(), |off| format!("{off}; {why}"));
            let about = [("why", &*why), ("before", before)];
            steps.talk.warn(&of_updates("not_restored", &about));
            let mut about = of("rollback failed");
            about.push(("error", &why));
            steps.note("update", &about);
        }
    }
    Ok(code)
}

/// Has the updated Jarvis see that its Rust programs are there, and returns the exit code.
///
/// Only its own code knows for sure what it needs. The services run by now and nothing is undone:
/// the next update tries again.
fn programs(steps: &mut Steps<'_>, root: &Path) -> i32 {
    match steps.programs(root) {
        Ok(there) => i32::from(!there), // it said why
        Err(why) => {
            steps.no_programs(&why.to_string());
            1
        }
    }
}

/// The newest event of a kind in the audit log.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Last {
    pub result: String,
    pub at: String,
}

/// The line of `jarvisctl doctor` about the updates of Strata. `None` without one of this computer.
/// `last` is the result of its last update in the audit log.
pub fn strata_note(steps: &mut Steps<'_>, strata: &Strata, last: &str) -> Option<String> {
    let found = Installed::here(strata, steps.place, &mut *steps.ways)?.check();
    let is_behind = found.as_ref().is_ok_and(Versions::behind);
    let is_off = is_behind && {
        let state = steps.settled(&steps.place.folders.home, STRATA);
        matches!(state, Some(State::Inactive | State::Failed))
    };
    Some(strataupdate::note(found, last, is_off))
}

/// The lines of `jarvisctl doctor` about updates. Nothing is fetched for Jarvis: they go by the last
/// time that was done. Strata is asked for its feed.
///
/// `jarvis` and `strata` are the last updates of each in the audit log.
///
/// # Errors
///
/// The settings cannot be read.
pub fn notes(
    steps: &mut Steps<'_>,
    jarvis: Option<&Last>,
    strata: Option<&Last>,
) -> Result<Vec<String>, Trouble> {
    let settings = steps.place.settings()?.values;
    let of_update = |name: &str| settings.get("update").and_then(|update| update.get(name));
    let branch = of_update("branch").and_then(|branch| branch.as_str());
    let newer = match known(steps, branch.unwrap_or_default()) {
        Ok(None) => of_updates("is_current", &[]),
        Ok(Some(commit)) => of_updates("is_newer", &[("commit", start_of(&commit))]),
        Err(why) => of_updates("is_unknown", &[("why", &why.to_string())]),
    };
    let timer = format!("{}/{UPDATE_TIMER}", steps.place.unit_folder());
    let auto = match of_update("auto") == Some(&true.into()) {
        false => "off".to_owned(),
        true if Path::new(&timer).is_file() => "on".to_owned(),
        true => of_updates("no_timer", &[]),
    };
    let last = match jarvis {
        None => of_updates("no_result", &[]),
        Some(Last { result, at }) => of_updates("last_result", &[("result", result), ("at", at)]),
    };
    let mut lines = vec![
        of_updates("note_available", &[("what", &newer)]),
        of_updates("note_auto", &[("what", &auto)]),
        of_updates("note_last", &[("what", &last)]),
    ];
    let here = Strata::of(&settings, Mode::Normal);
    let last = strata.map(|last| &*last.result).unwrap_or_default();
    lines.extend(strata_note(steps, &here, last));
    if unfinished::is_left(steps.place) {
        let what = of_updates("cut_short", &[]);
        lines.push(of_updates("note_cut_short", &[("what", &what)]));
    }
    Ok(lines)
}

/// The newest commit that Git has of the remote, or `None` when the checkout is there.
fn known(steps: &mut Steps<'_>, branch: &str) -> Result<Option<String>, Trouble> {
    let checkout = Checkout::installed(steps, branch)?;
    let before = checkout.head(steps)?;
    let reference = checkout.remote_ref();
    let known = steps.read_git(&checkout.root, &["rev-parse", "--verify", &reference])?;
    checkout.forward(steps, &before, &known)?;
    Ok((before != known).then_some(known))
}
