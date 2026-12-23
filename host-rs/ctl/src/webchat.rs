//! `jarvisctl webchat`: who may enter Jarvis Web, what each account may use and has used, and what
//! the owner switches. `serve` starts `jarvis-web` or is Python's.
//!
//! Every rule about an account is `jarvis_accounts`', which the web server has too. The two share
//! the files, so a server that runs goes by a change from its next request on. All this acts, so once
//! it began nothing is left to Python.

use std::{
    env,
    fmt::Display,
    io::{self, Write as _},
    os::unix::process::CommandExt as _,
    path::{Component, Path, PathBuf},
    process::{Command, ExitCode},
    time::Duration,
};

use jarvis_accounts::{
    Db,
    access::Access,
    clock, site,
    usage::{Limits, ON_THE_SERVER, Usage},
    words::{Patterns, strip},
};
use jarvis_program::pyjson;
use jarvis_services::{Place, files};
use jarvis_settings::{folders::Folders, words::quoted};
use serde_json::Value;

use crate::{
    doctor::{printable, programs},
    door::{Answer, noted},
    line::{Asked, LINE, filled},
    status::{self, Settings},
};

/// How long to wait while a server or another command writes to a file, as the server waits.
const ACCESS_WAIT: Duration = Duration::from_secs(5);
const USAGE_WAIT: Duration = Duration::from_secs(10);
/// How the script ends without its program, too: systemd does not start the server again then.
const NO_PROGRAM: u8 = 127;
/// `MEMORY` in `webchat/front.py` says why.
const LARGE: (&str, &str) = ("MALLOC_MMAP_THRESHOLD_", "1048576");
/// How far back `usage` looks at what the model server had in its cache.
const DAY: f64 = 86_400.0;

/// What is done to the accounts of a site.
enum Does {
    Allow {
        account: String,
        as_owner: bool,
    },
    Revoke(String),
    Tier {
        tier: String,
        account: String,
    },
    Usage,
    /// The use of one account, or of all.
    Reset(Option<String>),
    /// Closes the site, opens it, or only says which it is.
    Maintenance(Option<bool>),
}

/// Why a command did not do what it was asked: what is said, and the exit code.
struct Failed(String, u8);

type Done = Result<String, Failed>;

fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.webchat[name], about)
}

impl Failed {
    /// What was asked for cannot be done.
    fn wrong(why: &str) -> Self {
        Self(said("wrong", &[("why", &said(why, &[]))]), 2)
    }

    /// A file could not be read or changed.
    fn at(file: &Path) -> impl Fn(anyhow::Error) -> Self {
        move |why| {
            let file = file.display().to_string();
            let about = [("file", &*file), ("why", &format!("{why:#}"))];
            Self(said("failed", &about), 1)
        }
    }
}

/// Whether this program does it, and not Python.
pub fn does(asked: &Asked) -> bool {
    asked.action.is_some_and(|action| action != "serve") && asked.is_whole()
}

/// Becomes `jarvis-web`, when the settings say that it is the first program of Jarvis Web. `None` for
/// Python, which starts that program otherwise and says what is wrong with a line or the settings.
///
/// Nothing serves in its place when it cannot be used: the owner chose it, and is told what to do.
pub fn serve(asked: &Asked, options: &[&str], environment: &Path) -> Option<Answer> {
    if !asked.is_whole() {
        return None;
    }
    let python = environment.join("bin/python");
    let place = Place::chosen(&python)?;
    let Settings { values, notes } = status::settings(&place)?;
    if !programs::starts_the_web(&values) {
        return None;
    }
    let home = Folders::of_user()?.home;
    let program = programs::of_the_web(&values, environment.parent()?, &home);
    let mut command = Command::new(program.as_deref().unwrap_or(Path::new("")));
    command
        .arg("serve")
        .arg(python)
        .args(options)
        .env(LARGE.0, LARGE.1);
    let goes = Answer::Goes(Box::new(move || {
        let (why, fix) = match program {
            Ok(path) => {
                let failed = command.exec();
                (
                    format!("{} cannot be started: {failed}", path.display()),
                    String::new(),
                )
            }
            Err(wrong) => wrong,
        };
        let why = said("not_whole", &[("why", &why), ("fix", &fix)]);
        eprintln!("{}", said("wrong", &[("why", why.trim_end())]));
        ExitCode::from(NO_PROGRAM)
    }));
    Some(noted(notes, goes, false))
}

/// Does what is asked for when the answer is given, once. `None` for Python.
pub fn answer(asked: &Asked, place: &Place) -> Option<Answer> {
    if !does(asked) {
        return None;
    }
    let owned = |name| asked.value(name).map(str::to_owned);
    let switch = asked.value("switch").map(|switch| switch == "on");
    let what = match asked.action? {
        "filter" => {
            let name = owned("name").filter(|name| !name.is_empty());
            let file = filters_file(place);
            return Some(goes(move || filters(name.as_deref(), switch, &file)));
        }
        "allow" => Does::Allow {
            account: owned("account")?,
            as_owner: asked.has("--owner"),
        },
        "revoke" => Does::Revoke(owned("account")?),
        "tier" => Does::Tier {
            tier: owned("tier")?,
            account: owned("account")?,
        },
        "usage" => Does::Usage,
        "reset-usage" if asked.has("--all") => Does::Reset(None),
        "reset-usage" => match owned("account").filter(|account| !account.is_empty()) {
            None => return Some(goes(|| Err(Failed(said("reset_whom", &[]), 2)))),
            account => Does::Reset(account),
        },
        "maintenance" => Does::Maintenance(switch),
        _ => return None,
    };
    // Python says what is wrong with the settings.
    let settings = match what {
        Does::Tier { .. } | Does::Usage => Some(status::settings(place)?),
        _ => None,
    };
    let folder = folder(asked.value("--state-dir")?)?;
    Some(goes(move || what.done(&folder, settings.as_ref())))
}

fn goes(work: impl FnOnce() -> Done + 'static) -> Answer {
    Answer::Goes(Box::new(move || match work() {
        Ok(said) => match io::stdout().write_all(said.as_bytes()) {
            Ok(()) => ExitCode::SUCCESS,
            Err(_) => ExitCode::FAILURE,
        },
        Err(Failed(why, code)) => {
            eprintln!("{why}");
            ExitCode::from(code)
        }
    }))
}

/// A folder as Python's `Path` has it: `.` is the one the command runs in.
fn folder(typed: &str) -> Option<PathBuf> {
    let parts = Path::new(typed).components();
    let named: PathBuf = parts.filter(|part| *part != Component::CurDir).collect();
    match named.as_os_str().is_empty() {
        false => Some(named),
        true if typed.is_empty() => Some(".".into()),
        true => env::current_dir().ok(),
    }
}

/// Which provider an account that was typed is one of.
fn provider(account: &str) -> &'static str {
    if account.contains('@') {
        "google"
    } else {
        "discord"
    }
}

/// The settings that say how much each tier may use. What they say of themselves comes first.
fn limits(settings: Option<&Settings>) -> anyhow::Result<Limits> {
    let Some(Settings { values, notes }) = settings else {
        return Ok(Limits::default());
    };
    for note in notes {
        eprintln!("{note}");
    }
    Ok(serde_json::from_value(values["testers"].clone())?)
}

impl Does {
    fn done(self, folder: &Path, settings: Option<&Settings>) -> Done {
        let access_file = folder.join("access.sqlite3");
        if let Self::Maintenance(closed) = self {
            return maintenance(folder, &access_file, closed);
        }
        let usage_file = folder.join("usage.sqlite3");
        let (broken, usage_broken) = (Failed::at(&access_file), Failed::at(&usage_file));
        let access = Access {
            db: Db::new(access_file.clone(), ACCESS_WAIT),
            patterns: Patterns::of_contract().map_err(&broken)?,
            is_local: false,
        };
        // Made only once the account that is named is known.
        let usage = || {
            let usage = Usage {
                db: Db::new(usage_file.clone(), USAGE_WAIT),
                limits: limits(settings)?,
                actor: ON_THE_SERVER,
            };
            usage.prepare()?;
            anyhow::Ok(usage)
        };
        let no_account = || Failed::wrong("no_account");
        match self {
            Self::Allow { account, as_owner } => {
                checked(&access, &account)?;
                access.prepare().map_err(&broken)?;
                let approved = access.approve(provider(&account), &account, as_owner);
                approved.map_err(&broken)?.ok_or_else(no_account)?;
                Ok(said("approved", &[]) + "\n")
            }
            Self::Revoke(account) => {
                checked(&access, &account)?;
                access.prepare().map_err(&broken)?;
                let withdrawn = access.withdraw(provider(&account), &account);
                withdrawn
                    .map_err(&broken)?
                    .then_some(())
                    .ok_or_else(no_account)?;
                Ok(said("revoked", &[]) + "\n")
            }
            Self::Tier { tier, account } => {
                let profiles = signed_in(&access, &account, &broken)?;
                let profiles: Vec<_> = profiles.iter().map(String::as_str).collect();
                let set = usage().and_then(|usage| usage.set_tier(&profiles, &tier));
                set.map_err(&usage_broken)?;
                Ok(said("tier", &[("tier", &tier)]) + "\n")
            }
            Self::Reset(account) => {
                let profiles = match account {
                    Some(account) => signed_in(&access, &account, &broken)?,
                    None => {
                        access.prepare().map_err(&broken)?;
                        let listed = access.listed().map_err(&broken)?;
                        let mut all: Vec<_> =
                            listed.into_iter().flat_map(|one| one.profiles).collect();
                        all.sort_unstable();
                        all.dedup();
                        all
                    }
                };
                let profiles: Vec<_> = profiles.iter().map(String::as_str).collect();
                let reset = usage().and_then(|usage| usage.reset(&profiles, "all"));
                reset.map_err(&usage_broken)?;
                let name = if profiles.len() == 1 {
                    "reset_one"
                } else {
                    "reset"
                };
                Ok(said(name, &[("count", &profiles.len().to_string())]) + "\n")
            }
            Self::Usage => {
                access.prepare().map_err(&broken)?;
                let usage = usage().map_err(&usage_broken)?;
                shown(&access, &usage, &broken, &usage_broken)
            }
            Self::Maintenance(_) => Ok(String::new()),
        }
    }
}

/// Refuses what names no account before any file is made or changed.
fn checked(access: &Access, account: &str) -> Result<(), Failed> {
    let is_one = match provider(account) {
        "google" => access.patterns.email(account).is_some(),
        _ => access.patterns.is_discord(account),
    };
    is_one
        .then_some(())
        .ok_or_else(|| Failed::wrong("no_account"))
}

/// The profiles of one approved person, at least one.
fn signed_in(
    access: &Access,
    account: &str,
    broken: &impl Fn(anyhow::Error) -> Failed,
) -> Result<Vec<String>, Failed> {
    checked(access, strip(account))?;
    access.prepare().map_err(broken)?;
    let profiles = access.profiles_of(provider(account), account);
    let profiles = profiles.map_err(broken)?.unwrap_or_default();
    match profiles.is_empty() {
        true => Err(Failed::wrong("nobody")),
        false => Ok(profiles),
    }
}

/// Each account's tier and use, then the share of prompt tokens the model server had in its cache.
fn shown(
    access: &Access,
    usage: &Usage,
    broken: &impl Fn(anyhow::Error) -> Failed,
    usage_broken: &impl Fn(anyhow::Error) -> Failed,
) -> Done {
    let mut lines = String::new();
    for person in access.listed().map_err(broken)? {
        let entry = &person.entry;
        let label = ["label", "id"].map(|name| entry[name].as_str().unwrap_or_default());
        let label = if label[0].is_empty() {
            label[1]
        } else {
            label[0]
        };
        for profile in &person.profiles {
            let used = usage.of(profile, || access.is_owner(profile));
            let used = used.map_err(usage_broken)?;
            let windows = ["five_hours", "week"].map(|name| {
                let count = |what: &str| used[name][what].as_i64().map(grouped);
                let limit = count("limit").map_or(String::new(), |limit| format!("/{limit}"));
                let used = count("used").unwrap_or_default();
                format!("{} {used}{limit}", said(name, &[]))
            });
            let paused = match used["paused"] == true {
                true => said("paused", &[]),
                false => String::new(),
            };
            let about = [
                ("label", &*printable(label)),
                ("tier", used["tier"].as_str().unwrap_or_default()),
                ("paused", &paused),
                ("windows", &windows.join(", ")),
            ];
            lines += &(said("account", &about) + "\n");
        }
    }
    let share = usage.cache_share(clock() - DAY).map_err(usage_broken)?;
    let share = share.map_or_else(
        || said("cache_none", &[]),
        |share| {
            said(
                "cache_share",
                &[("share", &format!("{:.0}%", share * 100.0))],
            )
        },
    );
    Ok(lines + &said("cache", &[("share", &share)]) + "\n")
}

/// A count with a comma before each three digits.
fn grouped(count: i64) -> String {
    let digits = count.unsigned_abs().to_string();
    let mut said = if count < 0 { "-" } else { "" }.to_owned();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            said.push(',');
        }
        said.push(digit);
    }
    said
}

/// Closes a site to everyone but its owners, opens it again, or says which it is.
fn maintenance(folder: &Path, access_file: &Path, closed: Option<bool>) -> Done {
    if !access_file.is_file() {
        let folder = folder.display().to_string();
        return Err(Failed(said("no_state", &[("folder", &folder)]), 2));
    }
    let mark = folder.join("maintenance");
    if let Some(closed) = closed {
        let switched = site::close(&mark, closed);
        switched.map_err(|why| Failed::at(&mark)(why.into()))?;
    }
    let state = if site::is_closed(&mark) {
        "closed"
    } else {
        "open"
    };
    Ok(said(state, &[]) + "\n")
}

/// Where the choice of the web filters is kept, the same for both profiles.
pub fn filters_file(place: &Place) -> PathBuf {
    Path::new(&place.live_state()).join("web-filters.json")
}

/// Says which web filters hold for everyone but the owner, after one was switched (ADR 0079).
fn filters(name: Option<&str>, switch: Option<bool>, file: &Path) -> Done {
    let wrong = |why: &dyn Display| Failed(said("filter_wrong", &[("why", &why.to_string())]), 2);
    let known = jarvis_filter::filters();
    let mut chosen = site::chosen(file);
    if let Some(name) = name {
        let Some(on) = switch else {
            return Err(Failed(said("filter_how", &[]), 2));
        };
        let about = [("name", &*quoted(name))];
        let Some(filter) = known.iter().find(|filter| filter.name == name) else {
            return Err(wrong(&said("filter_unknown", &about)));
        };
        if !filter.has_switch {
            return Err(wrong(&said("filter_fixed", &about)));
        }
        chosen.insert(name.to_owned(), on.into());
        let text = pyjson::dumps(&Value::Object(chosen.clone())) + "\n";
        let path = file.display().to_string();
        files::write(&path, text.as_bytes(), files::PRIVATE).map_err(|why| wrong(&why))?;
    }
    let lines = known.iter().map(|filter| {
        let state = match (filter.has_switch, filter.is_on(&chosen)) {
            (false, _) => "filter_always",
            (true, true) => "filter_on",
            (true, false) => "filter_off",
        };
        let state = said(state, &[]);
        let about = [
            ("name", &*filter.name),
            ("state", &state),
            ("about", &filter.about),
        ];
        said("filter", &about) + "\n"
    });
    Ok(lines.collect())
}
