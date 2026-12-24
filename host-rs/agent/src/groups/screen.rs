//! The windows on the screen and pictures of it (`pc/windows.py`, `pc/screenshot.py`): they are listed, one is changed or
//! closed, and what shows is saved, copied and looked at.
//!
//! A window is named by its program, or by the number that this request was shown for it. The toolbox
//! spares the windows of games, and looks at the window that a call was bound to once more.

use std::{
    env,
    io::Read as _,
    path::{Path, PathBuf},
    time::Duration,
};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_gate::{Args, Request};
use jarvis_operations::Channel;
use jarvis_pictures::{PC_PIXELS, Picture, SHOWN_SIDE, prepare_up_to, prepare_within};
use jarvis_settings::folders::expanded;
use jarvis_system::{file, until::Until};
use jarvis_tools_desktop::windows::{at, workspace_of};
use jiff::ZonedDateTime;
use serde_json::{Value, json};

use super::{
    desktop::{self, PROCESS, found, say},
    listed::{Listed, Unseen},
    shown, spawned, stats,
};
use crate::tool::{Asked, Done, Failed, Group, How, OWN};

const LISTS: &str = "pc_windows";
const CHANGES: &str = "pc_window";
const CLOSES: &str = "pc_window_close";
const PICTURES: &str = "pc_screenshot";
/// The window that a call was looked at for, as the toolbox gave it.
const BOUND: [&str; 4] = ["address", "stable", "app", "title"];
/// What takes and copies a picture needs to find the screen.
const SCREEN: [&str; 4] = ["PATH", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "TMPDIR"];
/// Where Omarchy saves screenshots, when the user chose a folder.
const CHOSEN: [&str; 2] = ["OMASNAP_SCREENSHOT_DIR", "OMARCHY_SCREENSHOT_DIR"];
/// Pictures of four large monitors fit well within this.
const LARGEST: u64 = 64 << 20;
/// How long a picture may take to begin.
const PICTURE_FOR: Duration = Duration::from_secs(30);

#[derive(Default)]
pub struct Screen {
    /// Windows as the toolbox tells them apart, by their numbers.
    listed: Listed<Value>,
}

fn text<'a>(value: &'a Value, name: &str) -> &'a str {
    value[name].as_str().unwrap_or_default()
}

fn word<'a>(args: &'a Args, name: &str) -> Option<&'a str> {
    args.get(name).and_then(Value::as_str)
}

fn failed(part: &str, what: &str) -> Failed {
    Failed::new(How::Failed, say(part, what, &[]))
}

/// What the toolbox did, once it is known which windows are open: what PC audio opened and is closed now
/// is forgotten. `whose` words the summary of the call has: those of a program where it names a window.
fn known(said: Value, whose: &str) -> Result<Value, Failed> {
    let open = ["done", "failed"].map(|end| said[end]["open"].as_array());
    if let Some(open) = open.into_iter().flatten().next() {
        spawned::keep_only(open);
    }
    found(said, whose)
}

/// What the toolbox must know to change a window.
fn setting(asked: &Asked<'_>) -> Value {
    let request = &asked.moment.request;
    let allowed = desktop::listing_or_remembered();
    let mut setting = json!({
        "caller": desktop::caller(asked),
        "socket": stats::hyprland(),
        "opened": if request.foreign { spawned::windows() } else { Vec::new() },
        "outside": request.outside.iter().any(|origin| !allowed.contains(origin)),
    });
    for (name, folders) in desktop::folders(asked.desk) {
        setting[name] = folders;
    }
    setting
}

/// Refuses a request that may not change windows, or not close them: what others wrote may steer that.
fn may(asked: &Asked<'_>) -> Result<(), Failed> {
    let part = part(asked);
    let action = say(part, "action", &[]);
    let rule = desktop::owner_only(action.clone(), None);
    asked.moment.allows(&rule)?;
    if part != "close" {
        return Ok(());
    }
    let read = Request {
        outside: asked.moment.request.outside.clone(),
        ..Request::default()
    };
    let rule = desktop::owner_only(action, Some(desktop::listing_or_remembered()));
    let refused = rule.refuses(&read, false);
    refused.map_or(Ok(()), |why| Err(Failed::new(How::Refused, why)))
}

/// The words that a call has its own of.
fn part(asked: &Asked<'_>) -> &'static str {
    if asked.tool.name == CLOSES {
        "close"
    } else {
        "window"
    }
}

/// How a call named its window, to look for it once more.
fn naming(args: &Args) -> Option<(&'static str, Value)> {
    let name = ["window", "program"]
        .into_iter()
        .find(|name| args.contains_key(*name))?;
    Some((name, args[name].clone()))
}

fn address(picture: &Picture) -> String {
    let bytes = STANDARD.encode(&picture.bytes);
    format!("data:{};base64,{bytes}", picture.mime)
}

/// Where Omarchy saves screenshots.
fn folder(asked: &Asked<'_>) -> PathBuf {
    let home = asked.desk.place.home();
    let chosen = CHOSEN.into_iter().filter_map(|name| env::var(name).ok());
    let mut chosen = chosen.filter_map(|path| expanded(&path, home));
    let folder = chosen.find(|path| path.is_absolute());
    let folder = folder.unwrap_or_else(|| home.join("Pictures/Screenshots"));
    // As Python writes a path, without what says nothing.
    folder.components().collect()
}

/// Whether a file has the name of a picture that was taken then.
fn is_named(path: &Path, stamp: &str) -> bool {
    let name = path.file_name().and_then(|name| name.to_str());
    let rest = name.and_then(|name| name.strip_prefix("screenshot-")?.strip_prefix(stamp));
    let Some(count) = rest.and_then(|rest| rest.strip_suffix(".png")) else {
        return false;
    };
    let digits = count.strip_prefix('-').unwrap_or_default().as_bytes();
    count.is_empty()
        || digits.len() <= 2
            && digits.first().is_some_and(|first| *first != b'0')
            && digits.iter().all(u8::is_ascii_digit)
}

/// A picture that was saved. It waits for no pipe, follows no link and reads no endless file.
fn saved(path: &Path) -> Option<Vec<u8>> {
    let mut bytes = Vec::new();
    let file = file::written(path)?;
    file.take(LARGEST + 1).read_to_end(&mut bytes).ok()?;
    (bytes.len() as u64 <= LARGEST).then_some(bytes)
}

fn screenshot(asked: &Asked<'_>, window: Option<Value>) -> Result<Done, Failed> {
    let stamp = ZonedDateTime::now()
        .strftime("%Y-%m-%d_%H-%M-%S")
        .to_string();
    let mut args = json!(asked.args);
    args["stamp"] = (*stamp).into();
    args["window"] = window.into();
    let folder = folder(asked);
    let setting = json!({
        "caller": desktop::caller(asked),
        "socket": stats::hyprland(),
        "folder": folder,
        "environment": desktop::environment(&SCREEN),
        "largest": LARGEST,
        "until": Until::after(PICTURE_FOR),
    });
    let error = say("screenshot", "error", &[]);
    let missing = say("screenshot", "failed", &[("why", &error)]);
    let said = desktop::acted(asked, PICTURES, args, setting, &missing, OWN)?;
    let taken = known(said, OWN)?;
    let path = Path::new(text(&taken, "path"));
    if path.parent() != Some(&folder) || !is_named(path, &stamp) {
        return Err(Failed::new(How::Uncertain, desktop::lost()));
    }
    let of = word(asked.args, "of").unwrap_or_default();
    // A program's own words are not Jarvis's, whatever else the answer says.
    let (what, names_program) = match (of, word(asked.args, "workspace")) {
        ("screen", _) => (say("screenshot", "screen", &[]), false),
        ("workspace", Some(named)) => {
            let place = at(workspace_of(named));
            (say("screenshot", "windows", &[("place", &place)]), false)
        }
        _ => (text(&taken, "what").to_owned(), true),
    };
    let bytes = saved(path).ok_or_else(|| failed("screenshot", "unsaved"))?;
    Ok(shown_as(
        asked,
        path,
        &what,
        names_program,
        taken["copied"] == true,
        &bytes,
    ))
}

/// Shows a picture to the model and in a chat, and says where it is.
fn shown_as(
    asked: &Asked<'_>,
    path: &Path,
    what: &str,
    names_program: bool,
    is_copied: bool,
    bytes: &[u8],
) -> Done {
    let part = |name: &str, with: &[(&str, &str)]| say("screenshot", name, with);
    let of = |path: &Path| {
        path.file_name()
            .map(|name| name.to_string_lossy().into_owned())
    };
    let name = of(path).unwrap_or_default();
    let look = prepare_up_to(bytes, PC_PIXELS).ok();
    let kept = if asked.desk.channel == Channel::Chat {
        in_chat(asked, bytes)
    } else {
        None
    };
    let also = part(if is_copied { "copied" } else { "not_copied" }, &[]);
    let mut text = part("taken", &[("shown", what), ("also", &also)]);
    if kept.is_some() {
        text += &part("in_chat", &[]);
    }
    if look.is_none() {
        text += &part("not_attached", &[]);
    }
    let folder = path.parent().and_then(of).unwrap_or_default();
    let spoken = if is_copied {
        "copied_spoken"
    } else {
        "taken_spoken"
    };
    let spoken = match names_program {
        true => String::new(),
        false => part(spoken, &[("shown", what), ("folder", &folder)]),
    };
    let caption = part("caption", &[("shown", what), ("name", &name)]);
    Done {
        origin: if names_program { PROCESS } else { OWN }.into(),
        spoken,
        note: part("file", &[("path", &path.to_string_lossy())]),
        picture: kept.map(|path| (path, caption)),
        looks: look
            .map(|look| (name, address(&look)))
            .into_iter()
            .collect(),
        ..Done::of(text)
    }
}

/// Keeps a picture for the window of a chat, small enough for one. It is saved all the same without.
fn in_chat(asked: &Asked<'_>, bytes: &[u8]) -> Option<String> {
    let picture = prepare_within(bytes, PC_PIXELS, SHOWN_SIDE).ok()?;
    let kept = shown::keep(&shown::folder(&asked.desk.place), &picture).ok()?;
    Some(kept.to_string_lossy().into_owned())
}

impl Screen {
    fn list(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let setting = json!({"socket": stats::hyprland()});
        let missing = say("windows", "unreadable", &[]);
        let said = desktop::looked(asked, LISTS, json!(asked.args), setting, &missing)?;
        let done = known(said, PROCESS)?;
        let (rows, windows) = (done["rows"].as_array(), done["windows"].as_array());
        let (rows, windows) = (rows.into_iter().flatten(), windows.into_iter().flatten());
        let listed = (1..).zip(windows.zip(rows)).map(|(number, (window, row))| {
            let window = json!([
                window["address"],
                window["stable"],
                window["klass"],
                window["pid"]
            ]);
            (number, window, row.as_str().unwrap_or_default().to_owned())
        });
        self.listed.keep(asked, listed, true);
        Ok(Done {
            origin: PROCESS.into(),
            note: text(&done, "note").into(),
            ..Done::of(text(&done, "text"))
        })
    }

    /// The window that a number of the list stands for.
    fn window(&self, asked: &Asked<'_>, number: &Value) -> Result<Value, Failed> {
        let seen = self
            .listed
            .seen(asked.moment, number.as_u64().unwrap_or_default());
        seen.map_err(|unseen| {
            let what = match unseen {
                Unseen::Unlisted => "unlisted",
                Unseen::Unread => "unread",
            };
            let with = [("number", &*number.to_string())];
            Failed::new(How::Failed, say("windows", what, &with))
        })
    }

    /// The window a call names, for the toolbox: as it was listed, or by its program.
    fn whose(&self, asked: &Asked<'_>) -> Result<Value, Failed> {
        match naming(asked.args) {
            Some(("window", number)) => Ok(json!({"window": self.window(asked, &number)?})),
            Some((_, program)) => Ok(json!({"program": program})),
            None => Err(failed("window", "which")),
        }
    }

    /// What a call asks of the toolbox, before it is bound to a window and after.
    fn wanted(&self, asked: &Asked<'_>) -> Result<Value, Failed> {
        may(asked)?;
        if asked.tool.name == CLOSES {
            return Ok(json!({"named": self.whose(asked)?}));
        }
        let action = word(asked.args, "action");
        let workspace = word(asked.args, "workspace").filter(|_| action == Some("move"));
        if action == Some("move") && workspace.is_none() {
            return Err(failed("window", "which_workspace"));
        }
        let mut wanted = json!({"named": self.whose(asked)?, "action": action});
        if let Some(workspace) = workspace {
            wanted["workspace"] = workspace.into();
        }
        Ok(wanted)
    }

    /// Binds a call to the window that it names, which the audit log then has.
    fn bind(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        let wanted = self.wanted(asked)?;
        let check = if asked.tool.name == CLOSES {
            "check_close"
        } else {
            "check_window"
        };
        let missing = say("windows", "unreadable", &[]);
        let mut bound = Args::new();
        bound.extend(naming(asked.args).map(|(name, it)| (name.to_owned(), it)));
        for name in ["action", "workspace"] {
            if let Some(it) = wanted.get(name) {
                bound.insert(name.into(), it.clone());
            }
        }
        let said = desktop::looked(asked, check, wanted, setting(asked), &missing)?;
        let checked = known(said, PROCESS)?;
        let window = &checked["window"];
        // Another tool refused for a fullscreen game is no reason to change that window.
        if asked.tool.name == CHANGES && checked["leaves"] == true && asked.moment.has_acted {
            let once = format!("fullscreen_off:{}", text(window, "address"));
            if asked.moment.refuses_once(&once) {
                let why = say("window", "leaves", &[("app", text(window, "app"))]);
                let step = say("window", "leaves_step", &[]);
                return Err(Failed::new(How::Nudged, why).said_by(PROCESS, step));
            }
        }
        bound.extend(BOUND.map(|name| (name.to_owned(), window[name].clone())));
        Ok(bound)
    }

    fn change(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let mut wanted = self.wanted(asked)?;
        let bound = BOUND.map(|name| (name.to_owned(), json!(word(asked.args, name))));
        wanted["bound"] = Value::Object(bound.into_iter().collect());
        // In Jarvis's own words, which name no program.
        let app = say("window", "listed", &[]);
        let missing = say(part(asked), "not_taken", &[("app", &app)]);
        let (tool, setting) = (&asked.tool.name, setting(asked));
        let said = desktop::acted(asked, tool, wanted, setting, &missing, PROCESS)?;
        let done = known(said, PROCESS)?;
        Ok(Done {
            origin: PROCESS.into(),
            is_ok: done["ok"] == true,
            has_acted: done["acted"] == true,
            note: text(&done, "note").into(),
            ..Done::of(text(&done, "text"))
        })
    }
}

impl Group for Screen {
    fn has(&self, tool: &str) -> bool {
        [LISTS, CHANGES, CLOSES, PICTURES].contains(&tool)
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        match &*asked.tool.name {
            CHANGES | CLOSES => self.bind(asked),
            _ => Ok(asked.args.clone()),
        }
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            LISTS => self.list(asked),
            PICTURES => {
                let action = say("screenshot", "action", &[]);
                asked.moment.allows(&desktop::owner_only(action, None))?;
                let is_of_one = word(asked.args, "of") == Some("window");
                let number = asked.args.get("window").filter(|_| is_of_one);
                let window = number.map(|number| self.window(asked, number));
                screenshot(asked, window.transpose()?)
            }
            _ => self.change(asked),
        }
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        let args = asked.args;
        let listed = say("window", "listed", &[]);
        let app = word(args, "app").unwrap_or(&listed);
        let what = match (&*asked.tool.name, word(args, "action")) {
            (CLOSES, _) => say("close", "asked", &[("app", app)]),
            (CHANGES, Some(action)) => {
                let place = word(args, "workspace").filter(|_| action == "move");
                let place = place.map_or_else(String::new, |named| at(workspace_of(named)));
                let with = [("app", app), ("place", &*place)];
                say("window", &format!("{action}_asked"), &with)
            }
            _ => return asked.tool.summary(args).unwrap_or_default(),
        };
        match word(args, "title").filter(|title| !title.is_empty()) {
            Some(title) => say("window", "titled", &[("asked", &what), ("title", title)]),
            None => what,
        }
    }

    fn delivered(&self, asked: &Asked<'_>, read: &str) -> bool {
        if asked.tool.name == LISTS {
            self.listed.was_read(asked, read);
        }
        false
    }
}

#[cfg(test)]
mod tests {
    use std::path::Path;

    use super::is_named;

    #[test]
    fn a_picture_has_the_name_that_its_time_gives_it() {
        let stamp = "2026-01-02_03-04-05";
        let is = |rest: &str| is_named(Path::new(&format!("/a/screenshot-{stamp}{rest}")), stamp);
        assert!([".png", "-2.png", "-99.png"].into_iter().all(is));
        let others = [
            "",
            "-.png",
            "-02.png",
            "-100.png",
            "-a.png",
            "2.png",
            ".png/b.png",
        ];
        assert!(!others.into_iter().any(is));
        assert!(!is_named(
            Path::new("/a/screenshot-2026-01-02_03-04-06.png"),
            stamp
        ));
    }
}
