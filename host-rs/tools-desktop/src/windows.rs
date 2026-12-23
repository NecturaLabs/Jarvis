//! The open windows, as Hyprland lists them, and their list for the model.

use std::{collections::BTreeSet, path::Path, sync::LazyLock};

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{
    entries::Programs,
    facts::{FACTS, say, whole},
    failed::Failed,
    game,
    hyprland::{Object, Start, listing, run, start, workspace},
    text::printable,
};

static ADDRESS: LazyLock<Regex> = LazyLock::new(|| whole(&FACTS.address));
static STABLE_ID: LazyLock<Regex> = LazyLock::new(|| whole(&FACTS.stable_id));

/// How a call names the workspace that is out of sight.
const BACKGROUND: &str = "background";

/// One window that is shown somewhere, with where it is and how. The names of the fields are Python's.
#[derive(Clone, Debug, Serialize)]
pub struct Window {
    pub address: String,
    /// Hyprland's own number for it, which no later window gets. Empty when it gave none.
    pub stable: String,
    #[serde(rename = "klass")]
    pub class: String,
    pub title: String,
    pub workspace: String,
    pub monitor: i64,
    pub x: i64,
    pub y: i64,
    pub width: i64,
    pub height: i64,
    pub focused: bool,
    pub fullscreen: bool,
    pub floating: bool,
    pub pid: i64,
    /// Hyprland lists it as a game's.
    pub game: bool,
}

/// What tells a window apart from a later one at the same address.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
pub struct Identity(String, String, String, pub i64);

impl Identity {
    /// Of a window as Hyprland lists it.
    pub fn of(client: &Object) -> Self {
        let text = |key: &str| client.get(key).and_then(Value::as_str).unwrap_or_default();
        let pid = client.get("pid").and_then(Value::as_i64);
        Self(
            text("address").to_owned(),
            stable(client),
            text("class").to_owned(),
            pid.unwrap_or_default(),
        )
    }
}

impl Window {
    pub fn identity(&self) -> Identity {
        let text = [&self.address, &self.stable, &self.class].map(Clone::clone);
        let [address, stable, class] = text;
        Identity(address, stable, class, self.pid)
    }

    /// Nothing for one that cannot be acted on. Any other field that is missing takes a harmless value,
    /// so that a fullscreen window is never missed for an odd field.
    pub fn read(client: &Object) -> Option<Self> {
        let text = |key: &str| client.get(key).and_then(Value::as_str).unwrap_or_default();
        let number = |key: &str| client.get(key).and_then(Value::as_i64);
        let flag = |key: &str| client.get(key) == Some(&Value::Bool(true));
        let address = text("address");
        if !ADDRESS.is_match(address) || !flag("mapped") {
            return None;
        }
        let (x, y) = pair(client.get("at")).unwrap_or_default();
        let (width, height) = pair(client.get("size")).unwrap_or_default();
        Some(Self {
            address: address.to_owned(),
            stable: stable(client),
            class: text("class").to_owned(),
            title: text("title").to_owned(),
            workspace: workspace(client, "workspace")?,
            monitor: number("monitor").unwrap_or(-1),
            x,
            y,
            width,
            height,
            focused: number("focusHistoryID") == Some(0),
            fullscreen: is_fullscreen(client),
            floating: flag("floating"),
            pid: number("pid").unwrap_or_default(),
            game: game::is_marked(client),
        })
    }

    /// The program's class as it may be said.
    pub fn app(&self) -> String {
        app(&self.class)
    }

    pub fn is_shown(&self, monitors: &[Monitor]) -> bool {
        monitors.iter().any(|monitor| {
            monitor.id == self.monitor
                && [&monitor.workspace, &monitor.special].contains(&&self.workspace)
        })
    }

    /// Whether it is fullscreen and may be a game's.
    pub fn is_game(&self, programs: &Programs) -> bool {
        self.fullscreen && game::may_be(&self.class, self.game, programs)
    }

    /// Sorts by workspace, those without a number last, then by where it is.
    fn place(&self) -> (u64, i64, i64, i64) {
        const LAST: u64 = 99;
        let number = &self.workspace;
        let is_number = !number.is_empty() && number.bytes().all(|byte| byte.is_ascii_digit());
        let number = if is_number { number.parse() } else { Ok(LAST) };
        (number.unwrap_or(u64::MAX), self.monitor, self.y, self.x)
    }

    fn row(&self, number: usize, monitors: &[Monitor]) -> String {
        let shown = if self.is_shown(monitors) {
            "shown"
        } else {
            "hidden"
        };
        let mut marks = vec![at(&self.workspace), say("windows", shown, &[])];
        for (on, word) in [
            (self.focused, "focused"),
            (self.fullscreen, "fullscreen"),
            (self.floating, "floating"),
        ] {
            if on {
                marks.push(say("windows", word, &[]));
            }
        }
        let with = [
            ("number", &*number.to_string()),
            ("app", &self.app()),
            ("title", &printable(&self.title, FACTS.limits.title)),
            ("marks", &marks.join(", ")),
        ];
        say("windows", "row", &with)
    }
}

/// Hyprland's own number for a window, or nothing.
fn stable(client: &Object) -> String {
    let found = client.get("stableId").and_then(Value::as_str);
    let stable = found.filter(|stable| STABLE_ID.is_match(stable));
    stable.unwrap_or_default().to_owned()
}

fn is_fullscreen(client: &Object) -> bool {
    ["fullscreen", "fullscreenClient"]
        .iter()
        .filter_map(|key| client.get(*key).and_then(Value::as_i64))
        .any(|mode| mode > 0)
}

/// One window for `open_app`, also one that cannot be acted on: none beside a game is missed.
#[derive(Debug)]
pub struct Placed {
    pub identity: Identity,
    pub workspace: String,
    pub fullscreen: bool,
    game: bool,
}

impl Placed {
    fn read(client: &Object) -> Self {
        let text = |key: &str| client.get(key).and_then(Value::as_str).unwrap_or_default();
        let pid = client.get("pid").and_then(Value::as_i64);
        let (address, class) = (text("address").to_owned(), text("class").to_owned());
        Self {
            identity: Identity(address, stable(client), class, pid.unwrap_or_default()),
            workspace: workspace(client, "workspace").unwrap_or_default(),
            fullscreen: is_fullscreen(client),
            game: game::is_marked(client),
        }
    }

    pub fn address(&self) -> &str {
        &self.identity.0
    }

    pub fn class(&self) -> &str {
        &self.identity.2
    }

    /// Whether it is fullscreen and may be a game's.
    pub fn is_game(&self, programs: &Programs) -> bool {
        self.fullscreen && game::may_be(self.class(), self.game, programs)
    }
}

fn app(class: &str) -> String {
    let class = printable(class, FACTS.limits.app);
    if class.is_empty() {
        return say("windows", "unnamed", &[]);
    }
    class
}

fn pair(value: Option<&Value>) -> Option<(i64, i64)> {
    match &value?.as_array()?[..] {
        [first, second] => Some((first.as_i64()?, second.as_i64()?)),
        _ => None,
    }
}

/// "on workspace 2", or "in the background".
pub fn at(workspace: &str) -> String {
    if workspace == FACTS.background {
        return say("place", "background", &[]);
    }
    say("place", "workspace", &[("workspace", workspace)])
}

/// The workspace that a call sends something to. Any other text is refused: it is put into what Hyprland
/// runs.
pub fn sent_to(named: &str) -> Result<&str, Failed> {
    let last = FACTS.workspaces;
    if named == BACKGROUND || (1..=last).any(|number| number.to_string() == named) {
        return Ok(workspace_of(named));
    }
    let last = last.to_string();
    Err(Failed::refused(say("place", "none", &[("last", &last)])))
}

/// The workspace that a call names.
pub fn workspace_of(named: &str) -> &str {
    if named == BACKGROUND {
        &FACTS.background
    } else {
        named
    }
}

/// One monitor, its place among the others and what it shows now.
pub struct Monitor {
    pub id: i64,
    pub name: String,
    pub x: i64,
    pub y: i64,
    /// In units of the layout, which are pixels divided by the scale.
    pub width: i64,
    pub height: i64,
    scale: f64,
    workspace: String,
    /// The special workspace shown over the other, or none.
    special: String,
}

#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_precision_loss,
    reason = "lengths on a desk, far below what these types hold"
)]
impl Monitor {
    /// Nothing for one that Hyprland does not describe whole: what is on screen is then unknown.
    fn read(found: &Object) -> Option<Self> {
        let number = |key| found.get(key)?.as_i64();
        let shows = |key| workspace(found, key).unwrap_or_default();
        let scale = found.get("scale")?.as_f64().filter(|scale| *scale > 0.0)?;
        let units = |pixels: i64| (pixels as f64 / scale).round_ties_even() as i64;
        let (mut width, mut height) = (number("width")?, number("height")?);
        if number("transform").is_some_and(|turned| turned % 2 != 0) {
            (width, height) = (height, width); // turned a quarter
        }
        Some(Self {
            id: number("id")?,
            name: found.get("name")?.as_str()?.to_owned(),
            x: number("x")?,
            y: number("y")?,
            width: units(width),
            height: units(height),
            scale,
            workspace: shows("activeWorkspace"),
            special: shows("specialWorkspace"),
        })
    }

    /// A length of the layout in pixels.
    pub fn pixels(&self, length: i64) -> i64 {
        (length as f64 * self.scale).round_ties_even() as i64
    }

    /// Whether the workspace is the one it shows, though a special one may cover it.
    pub fn has(&self, workspace: &str) -> bool {
        workspace == self.workspace
    }

    /// Whether the special workspace is shown over the other one.
    pub fn is_covered_by(&self, special: &str) -> bool {
        special == self.special
    }

    /// Whether the workspace is to be seen: a special one that is shown, or another that none covers.
    pub fn is_showing(&self, workspace: &str) -> bool {
        workspace == self.special || (workspace == self.workspace && self.special.is_empty())
    }
}

/// Hyprland, or nothing outside of it.
pub struct Desktop<'a> {
    pub socket: Option<&'a Path>,
}

impl Desktop<'_> {
    /// Every window, or why they are not known.
    pub fn windows(&self) -> Result<Vec<Window>, Failed> {
        let found = listing(self.socket, "j/clients");
        let found = found.ok_or_else(|| Failed::new(say("windows", "unreadable", &[])))?;
        Ok(found.iter().filter_map(Window::read).collect())
    }

    /// Every window that Hyprland lists, or nothing when it does not answer.
    pub fn placed(&self) -> Option<Vec<Placed>> {
        let found = listing(self.socket, "j/clients")?;
        Some(found.iter().map(Placed::read).collect())
    }

    /// The workspaces that are on screen, special ones included, or nothing when it does not answer.
    pub fn showing(&self) -> Option<BTreeSet<String>> {
        let found = listing(self.socket, "j/monitors").filter(|found| !found.is_empty())?;
        let shows = found.iter().flat_map(|monitor| {
            ["activeWorkspace", "specialWorkspace"].map(|key| workspace(monitor, key))
        });
        Some(shows.flatten().filter(|shown| !shown.is_empty()).collect())
    }

    pub fn start(&self, command: &str) -> Start {
        start(self.socket, command)
    }

    pub fn run(&self, lua: &str) -> bool {
        run(self.socket, lua)
    }

    pub fn monitors(&self) -> Result<Vec<Monitor>, Failed> {
        let found = listing(self.socket, "j/monitors").unwrap_or_default();
        let monitors: Option<Vec<_>> = found.iter().map(Monitor::read).collect();
        let monitors = monitors.filter(|monitors| !monitors.is_empty());
        monitors.ok_or_else(|| Failed::new(say("windows", "screens", &[])))
    }
}

/// The window that was listed, as it is among those that are open now.
pub fn still(listed: &Identity, windows: Vec<Window>) -> Result<Window, Failed> {
    let mut windows = windows.into_iter();
    let now = windows.find(|window| window.address == listed.0);
    let now = now.filter(|window| window.identity() == *listed);
    now.ok_or_else(|| {
        let gone = say("windows", "gone", &[("app", &app(&listed.2))]);
        Failed::new(gone).outside(say("windows", "gone_step", &[]))
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    workspace: Option<String>,
}

/// What `pc_windows` answers. The window of a row has that row's place.
#[derive(Debug, Serialize)]
pub struct Listed {
    pub text: String,
    pub note: String,
    pub rows: Vec<String>,
    pub windows: Vec<Window>,
    /// Every window that is open, on any workspace.
    pub open: Vec<Identity>,
}

/// Lists the windows by number, those of one workspace when the call names one.
pub fn list(asked: &Asked, desktop: &Desktop) -> Result<Listed, Failed> {
    let mut windows = desktop.windows()?;
    windows.sort_by_key(Window::place);
    let open: Vec<_> = windows.iter().map(Window::identity).collect();
    let wanted = asked.workspace.as_deref().map(workspace_of);
    if let Some(wanted) = wanted {
        windows.retain(|window| window.workspace == wanted);
    }
    let monitors = match desktop.monitors() {
        Ok(monitors) => monitors,
        Err(failed) => {
            return Err(Failed {
                open: Some(open),
                ..failed
            });
        }
    };
    let more = windows.len().saturating_sub(FACTS.limits.listed);
    windows.truncate(FACTS.limits.listed);
    let rows: Vec<_> = (1..)
        .zip(&windows)
        .map(|(number, window)| window.row(number, &monitors))
        .collect();
    let (text, note) = if rows.is_empty() {
        let scope = wanted.map(|wanted| format!(" {}", at(wanted)));
        let scope = scope.unwrap_or_default();
        (say("windows", "none", &[("scope", &scope)]), String::new())
    } else {
        let mut lines = vec![say("windows", "heading", &[])];
        lines.extend(rows.iter().cloned());
        if more > 0 {
            lines.push(say("windows", "more", &[("count", &more.to_string())]));
        }
        (lines.join("\n"), say("windows", "note", &[]))
    };
    Ok(Listed {
        text,
        note,
        rows,
        windows,
        open,
    })
}
