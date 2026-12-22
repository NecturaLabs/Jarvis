//! `pc_screenshot`: the screen, a workspace or one window, saved and copied.
//!
//! `grim` reads what is shown. A window is taken by Hyprland's own number for it, also on a workspace that is
//! not on screen, so nothing is moved, resized or focused for a picture. A workspace that is not on
//! screen is made from its windows, laid where they are.

use std::{
    fs::{self, OpenOptions},
    io::{self, Write as _},
    os::unix::fs::OpenOptionsExt as _,
    path::{Path, PathBuf},
    time::Duration,
};

use rustix::fs::OFlags;
use serde::{Deserialize, Serialize};

use crate::{
    caller::{Caller, may_act},
    facts::{FACTS, say},
    failed::Failed,
    picture::{Bad, Picture},
    run::{Environment, Limits, give, read},
    windows::{Desktop, Identity, Monitor, Window, at, still, workspace_of},
};

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Of {
    Screen,
    Workspace,
    Window,
    ActiveWindow,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    of: Of,
    workspace: Option<String>,
    /// The window that a number of the list stands for.
    window: Option<Identity>,
    /// The time for the file's name.
    stamp: String,
}

/// What a screenshot needs besides Hyprland.
#[derive(Deserialize)]
pub struct Setting {
    caller: Option<Caller>,
    /// Where it is saved.
    folder: PathBuf,
    environment: Environment,
    /// How large a picture may be, in bytes.
    largest: u64,
}

#[derive(Debug, Serialize)]
pub struct Taken {
    pub path: PathBuf,
    /// What it shows, in words.
    pub what: String,
    /// Whether those hold a program's own words.
    pub names_program: bool,
    pub copied: bool,
    /// Every window, when a listed one was looked for among them.
    pub open: Option<Vec<Identity>>,
}

pub fn take(asked: &Asked, setting: &Setting, desktop: &Desktop) -> Result<Taken, Failed> {
    may_act(setting.caller.as_ref(), &say("screenshot", "action", &[]))?;
    let mut open = None;
    match taken(asked, setting, desktop, &mut open) {
        Ok(taken) => Ok(Taken { open, ..taken }),
        Err(failed) => Err(Failed { open, ..failed }),
    }
}

fn taken(
    asked: &Asked,
    setting: &Setting,
    desktop: &Desktop,
    open: &mut Option<Vec<Identity>>,
) -> Result<Taken, Failed> {
    let camera = Camera { setting, desktop };
    let (data, what, names_program) = camera.take(asked, open)?;
    Picture::read(&data, FACTS.limits.pixels).map_err(bad)?;
    let path = save(&setting.folder, &asked.stamp, &data)?;
    let time = Duration::from_secs(FACTS.limits.copy_s);
    let types = ["--type", "image/png"];
    let copied = give("wl-copy", &types, &setting.environment, data, time);
    Ok(Taken {
        path,
        what,
        names_program,
        copied: copied.unwrap_or(false),
        open: None,
    })
}

/// No picture could be taken, and `why`.
fn untaken(why: &str) -> Failed {
    Failed::new(say("screenshot", "failed", &[("why", why)]))
}

fn cannot(why: &str) -> Failed {
    untaken(&say("screenshot", why, &[]))
}

fn needs(what: &str) -> Failed {
    Failed::new(say("screenshot", what, &[]))
}

fn bad(why: Bad) -> Failed {
    cannot(match why {
        Bad::Large => "large",
        Bad::Unreadable => "unreadable",
    })
}

struct Camera<'a> {
    setting: &'a Setting,
    desktop: &'a Desktop<'a>,
}

impl Camera<'_> {
    /// The picture, what it shows, and whether that names a program.
    fn take(
        &self,
        asked: &Asked,
        open: &mut Option<Vec<Identity>>,
    ) -> Result<(Vec<u8>, String, bool), Failed> {
        let window = match asked.of {
            Of::Screen => return Ok((self.grim(&[])?, say("screenshot", "screen", &[]), false)),
            Of::Workspace => {
                let named = asked.workspace.as_deref();
                let wanted = workspace_of(named.ok_or_else(|| needs("which_workspace"))?);
                let monitors = self.desktop.monitors()?;
                let data = self.workspace(wanted, &monitors, &self.desktop.windows()?)?;
                let place = at(wanted);
                return Ok((
                    data,
                    say("screenshot", "windows", &[("place", &place)]),
                    false,
                ));
            }
            Of::Window => {
                let listed = asked.window.as_ref().ok_or_else(|| needs("which_window"))?;
                let windows = self.desktop.windows()?;
                *open = Some(windows.iter().map(Window::identity).collect());
                still(listed, windows)?
            }
            Of::ActiveWindow => {
                let windows = self.desktop.windows()?;
                let focused = windows.into_iter().find(|window| window.focused);
                focused.ok_or_else(|| needs("no_focus"))?
            }
        };
        let shown = window.is_shown(&self.desktop.monitors()?);
        let place = if shown {
            String::new()
        } else {
            format!(", {}", at(&window.workspace))
        };
        let what = [("app", &*window.app()), ("place", &place)];
        Ok((
            self.window(&window)?,
            say("screenshot", "window", &what),
            true,
        ))
    }

    fn window(&self, window: &Window) -> Result<Vec<u8>, Failed> {
        if window.stable.is_empty() {
            return Err(cannot("no_window"));
        }
        self.grim(&["-T", &window.stable])
    }

    /// The workspace as its monitor shows it, or made from its windows.
    fn workspace(
        &self,
        workspace: &str,
        monitors: &[Monitor],
        windows: &[Window],
    ) -> Result<Vec<u8>, Failed> {
        if let Some(monitor) = monitors
            .iter()
            .find(|monitor| monitor.is_showing(workspace))
        {
            return self.grim(&["-o", &monitor.name]);
        }
        let on = windows
            .iter()
            .filter(|window| window.workspace == workspace);
        let mut on: Vec<_> = on.collect();
        let Some(first) = on.first() else {
            let place = at(workspace);
            return Err(untaken(&say("screenshot", "empty", &[("place", &place)])));
        };
        let screen = monitors.iter().find(|monitor| monitor.id == first.monitor);
        let screen = screen.ok_or_else(|| cannot("no_screen"))?;
        let pixels = |length: i64| screen.pixels(length);
        let size = |length: i64| usize::try_from(pixels(length)).unwrap_or_default();
        let (width, height) = (size(screen.width), size(screen.height));
        if width as u64 * height as u64 > FACTS.limits.pixels {
            return Err(cannot("large"));
        }
        let mut canvas = Picture::filled(width, height, FACTS.backdrop);
        // Tiled windows first, floating ones over them, a fullscreen one over everything.
        on.sort_by_key(|window| (window.fullscreen, window.floating));
        for window in on {
            let data = self.window(window)?;
            let picture = Picture::read(&data, FACTS.limits.pixels).map_err(bad)?;
            let (wide, high) = (size(window.width).max(1), size(window.height).max(1));
            if wide as u64 * high as u64 > FACTS.limits.pixels {
                return Err(cannot("large"));
            }
            let (x, y) = (pixels(window.x - screen.x), pixels(window.y - screen.y));
            canvas.lay(&picture.resized(wide, high), x, y);
        }
        canvas.write().ok_or_else(|| cannot("error"))
    }

    fn grim(&self, args: &[&str]) -> Result<Vec<u8>, Failed> {
        let limits = Limits {
            time: Duration::from_secs(FACTS.limits.capture_s),
            output: self.setting.largest,
        };
        let args = [&["-t", "png"], args, &["-"]].concat();
        let ran = read("grim", &args, &self.setting.environment, &limits);
        let ran = ran.map_err(|error| match error.kind() {
            io::ErrorKind::NotFound => cannot("missing"),
            io::ErrorKind::TimedOut => {
                let seconds = FACTS.limits.capture_s.to_string();
                untaken(&say("screenshot", "slow", &[("seconds", &seconds)]))
            }
            _ => cannot("error"),
        })?;
        if !ran.done || ran.output.is_empty() {
            return Err(cannot("error"));
        }
        if ran.output.len() as u64 > self.setting.largest {
            return Err(cannot("large"));
        }
        Ok(ran.output)
    }
}

/// Saves a picture for the user alone, under a name that nothing has yet.
fn save(folder: &Path, stamp: &str, data: &[u8]) -> Result<PathBuf, Failed> {
    let unsaved = |_| Failed::new(say("screenshot", "unsaved", &[]));
    fs::create_dir_all(folder).map_err(unsaved)?;
    for number in 1..=FACTS.limits.names {
        let more = if number == 1 {
            String::new()
        } else {
            format!("-{number}")
        };
        let path = folder.join(format!("screenshot-{stamp}{more}.png"));
        let mut options = OpenOptions::new();
        options
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(OFlags::NOFOLLOW.bits().cast_signed());
        let mut file = match options.open(&path) {
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
            opened => opened.map_err(unsaved)?,
        };
        if let Err(error) = file.write_all(data) {
            let _ = fs::remove_file(&path); // half a picture is none
            return Err(unsaved(error));
        }
        return Ok(path);
    }
    Err(needs("too_many"))
}
