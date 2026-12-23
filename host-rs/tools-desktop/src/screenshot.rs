//! `pc_screenshot`: the screen, a workspace or one window, saved and copied.
//!
//! `grim` reads what is shown. A window is taken by Hyprland's own number for it, also on a workspace that is
//! not on screen, so nothing is moved, resized or focused for a picture. A workspace that is not on
//! screen is made from its windows, laid where they are.

use std::{
    fs::{self, OpenOptions},
    io,
    os::unix::fs::OpenOptionsExt as _,
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_system::until::Until;
use rustix::fs::OFlags;
use serde::{Deserialize, Serialize};

use crate::{
    caller::{Caller, may_act},
    facts::{FACTS, say},
    failed::Failed,
    going::{Going, Over},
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
    /// Until when something may be begun, long before nobody waits for the answer any more.
    #[serde(default)]
    pub until: Until,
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

/// Takes one picture, saves it and copies it. Once it is too late, or nobody wants it any more, it begins
/// nothing: no picture is saved then, and one that was saved before is named, and not copied.
pub fn take(
    asked: &Asked,
    setting: &Setting,
    desktop: &Desktop,
    going: &Going,
) -> Result<Taken, Failed> {
    may_act(setting.caller.as_ref(), &say("screenshot", "action", &[]))?;
    let mut open = None;
    let camera = Camera {
        environment: &setting.environment,
        largest: setting.largest,
        desktop,
        going,
    };
    match camera.taken(asked, &setting.folder, &mut open) {
        Ok(taken) => Ok(Taken { open, ..taken }),
        Err(failed) => Err(Failed { open, ..failed }),
    }
}

/// What a watch looks at.
pub enum View<'a> {
    Screen,
    Workspace(&'a str),
    Window(&'a Window),
}

/// Why there is no picture, in words.
pub struct Why(pub String);

impl From<String> for Why {
    fn from(why: String) -> Self {
        Self(why)
    }
}

impl From<Failed> for Why {
    fn from(failed: Failed) -> Self {
        Self(failed.text)
    }
}

/// Takes one picture for a watch, as `take` does. It is neither saved nor copied.
pub fn look(
    view: &View,
    desktop: &Desktop,
    environment: &Environment,
    largest: u64,
    until: Until,
    is_stopped: &dyn Fn() -> bool,
) -> Result<Vec<u8>, Why> {
    let camera = Camera {
        environment,
        largest,
        desktop,
        going: &Going::new(until, is_stopped),
    };
    Ok(match view {
        View::Screen => camera.grim(&[])?,
        View::Workspace(workspace) => {
            camera.workspace(workspace, &desktop.monitors()?, &desktop.windows()?)?
        }
        View::Window(window) => camera.window(window)?,
    })
}

/// No picture could be taken, and `why`.
fn untaken(why: &str) -> Failed {
    Failed::new(say("screenshot", "failed", &[("why", why)]))
}

fn stopped() -> Failed {
    Failed::stopped(say("screenshot", "stopped", &[]))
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
    environment: &'a Environment,
    largest: u64,
    desktop: &'a Desktop<'a>,
    going: &'a Going<'a>,
}

fn read_picture(data: &[u8]) -> Result<Picture, Failed> {
    let may_have = |width, height| FACTS.limits.holds(width, height);
    Picture::read(data, may_have).map_err(bad)
}

impl Camera<'_> {
    fn taken(
        &self,
        asked: &Asked,
        folder: &Path,
        open: &mut Option<Vec<Identity>>,
    ) -> Result<Taken, Failed> {
        let (data, what, names_program) = self.take(asked, open)?;
        read_picture(&data)?;
        self.go_on()?;
        let path = save(folder, &asked.stamp, &data)?;
        let copied = self.go_on().is_ok() && self.copy(data);
        Ok(Taken {
            path,
            what,
            names_program,
            copied,
            open: None,
        })
    }

    /// Says whether something may still be begun.
    fn go_on(&self) -> Result<(), Failed> {
        self.going.on().map_err(|over| match over {
            Over::Stopped => stopped(),
            Over::Late => cannot("late"),
        })
    }

    fn copy(&self, data: Vec<u8>) -> bool {
        let time = Duration::from_secs(FACTS.limits.copy_s).min(self.going.left());
        let types = ["--type", "image/png"];
        let is_stopped = || self.going.is_stopped();
        give("wl-copy", &types, self.environment, data, time, &is_stopped).unwrap_or(false)
    }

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
        if !FACTS.limits.holds(width as u64, height as u64) {
            return Err(cannot("large"));
        }
        let mut canvas = Picture::filled(width, height, FACTS.backdrop);
        // Tiled windows first, floating ones over them, a fullscreen one over everything.
        on.sort_by_key(|window| (window.fullscreen, window.floating));
        for window in on {
            let data = self.window(window)?;
            let picture = read_picture(&data)?;
            let (wide, high) = (size(window.width).max(1), size(window.height).max(1));
            if !FACTS.limits.holds(wide as u64, high as u64) {
                return Err(cannot("large"));
            }
            let (x, y) = (
                pixels(window.x.saturating_sub(screen.x)),
                pixels(window.y.saturating_sub(screen.y)),
            );
            canvas.lay(&picture.resized(wide, high), x, y);
        }
        canvas.write().ok_or_else(|| cannot("error"))
    }

    fn grim(&self, args: &[&str]) -> Result<Vec<u8>, Failed> {
        self.go_on()?;
        let own = Duration::from_secs(FACTS.limits.capture_s);
        let left = self.going.left();
        let limits = Limits {
            time: own.min(left),
            is_stopped: &|| self.going.is_stopped(),
            output: self.largest,
        };
        let args = [&["-t", "png"], args, &["-"]].concat();
        let ran = read("grim", &args, self.environment, &limits);
        let ran = ran.map_err(|error| match error.kind() {
            io::ErrorKind::NotFound => cannot("missing"),
            io::ErrorKind::Interrupted => stopped(),
            io::ErrorKind::TimedOut if left < own => cannot("late"),
            io::ErrorKind::TimedOut => {
                let seconds = FACTS.limits.capture_s.to_string();
                untaken(&say("screenshot", "slow", &[("seconds", &seconds)]))
            }
            _ => cannot("error"),
        })?;
        if !ran.done || ran.output.is_empty() {
            return Err(cannot("error"));
        }
        if ran.output.len() as u64 > self.largest {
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
        write_whole(&mut file, &path, data).map_err(unsaved)?;
        return Ok(path);
    }
    Err(needs("too_many"))
}

/// Writes the file at `path`, or removes it: half a picture is none.
fn write_whole(file: &mut impl io::Write, path: &Path, data: &[u8]) -> io::Result<()> {
    file.write_all(data).inspect_err(|_| {
        let _ = fs::remove_file(path);
    })
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use super::*;

    /// A disk that is full after the first byte.
    struct Full(fs::File);

    impl io::Write for Full {
        fn write(&mut self, data: &[u8]) -> io::Result<usize> {
            if self.0.metadata()?.len() > 0 {
                return Err(io::ErrorKind::StorageFull.into());
            }
            self.0.write(&data[..1])
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn half_a_picture_is_removed() {
        let name = format!("jarvis-half-{}", std::process::id());
        let path = std::env::temp_dir().join(name);
        let mut full = Full(fs::File::create_new(&path).unwrap());
        assert!(write_whole(&mut full, &path, b"a picture").is_err());
        assert!(!path.exists());
        let mut file = fs::File::create_new(&path).unwrap();
        write_whole(&mut file, &path, b"a picture").unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"a picture");
        fs::remove_file(path).unwrap();
    }
}
