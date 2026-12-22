//! The open windows, as Hyprland lists them, and their list for the model.

use std::{path::Path, sync::LazyLock};

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{
    facts::{FACTS, say, whole},
    game,
    hyprland::{Object, listing, workspace},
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

impl Window {
    /// Nothing for one that cannot be acted on. Any other field that is missing takes a harmless value,
    /// so that a fullscreen window is never missed for an odd field.
    fn read(client: &Object) -> Option<Self> {
        let text = |key: &str| client.get(key).and_then(Value::as_str).unwrap_or_default();
        let number = |key: &str| client.get(key).and_then(Value::as_i64);
        let flag = |key: &str| client.get(key) == Some(&Value::Bool(true));
        let address = text("address");
        if !ADDRESS.is_match(address) || !flag("mapped") {
            return None;
        }
        let stable = text("stableId");
        let (x, y) = pair(client.get("at")).unwrap_or_default();
        let (width, height) = pair(client.get("size")).unwrap_or_default();
        let full = |key| number(key).is_some_and(|mode| mode > 0);
        Some(Self {
            address: address.to_owned(),
            stable: if STABLE_ID.is_match(stable) {
                stable
            } else {
                ""
            }
            .to_owned(),
            class: text("class").to_owned(),
            title: text("title").to_owned(),
            workspace: workspace(client, "workspace")?,
            monitor: number("monitor").unwrap_or(-1),
            x,
            y,
            width,
            height,
            focused: number("focusHistoryID") == Some(0),
            fullscreen: full("fullscreen") || full("fullscreenClient"),
            floating: flag("floating"),
            pid: number("pid").unwrap_or_default(),
            game: game::is_marked(client),
        })
    }

    /// The program's class as it may be said.
    fn app(&self) -> String {
        let class = printable(&self.class, FACTS.limits.app);
        if class.is_empty() {
            return say("windows", "unnamed", &[]);
        }
        class
    }

    fn is_shown(&self, monitors: &[Monitor]) -> bool {
        monitors
            .iter()
            .any(|monitor| monitor.id == self.monitor && monitor.shows.contains(&self.workspace))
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

/// One monitor and the workspaces it shows now, a special one over the other included.
struct Monitor {
    id: i64,
    shows: [String; 2],
}

impl Monitor {
    /// Nothing for one that Hyprland does not describe whole: what is on screen is then unknown.
    fn read(found: &Object) -> Option<Self> {
        found.get("name")?.as_str()?;
        found.get("scale")?.as_f64().filter(|scale| *scale > 0.0)?;
        for key in ["x", "y", "width", "height"] {
            found.get(key)?.as_i64()?;
        }
        let shows = ["activeWorkspace", "specialWorkspace"];
        Some(Self {
            id: found.get("id")?.as_i64()?,
            shows: shows.map(|key| workspace(found, key).unwrap_or_default()),
        })
    }
}

/// Every window, or why they are not known.
fn open(socket: Option<&Path>) -> Result<Vec<Window>, String> {
    let found = listing(socket, "j/clients");
    let found = found.ok_or_else(|| say("windows", "unreadable", &[]))?;
    Ok(found.iter().filter_map(Window::read).collect())
}

fn monitors(socket: Option<&Path>) -> Result<Vec<Monitor>, String> {
    let found = listing(socket, "j/monitors").unwrap_or_default();
    let monitors: Option<Vec<_>> = found.iter().map(Monitor::read).collect();
    let monitors = monitors.filter(|monitors| !monitors.is_empty());
    monitors.ok_or_else(|| say("windows", "screens", &[]))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    workspace: Option<String>,
}

/// What tells a window apart from a later one at its address: address, stable id, class and process.
type Identity = (String, String, String, i64);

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

/// Why there is no list, in words for the model.
#[derive(Debug, Serialize)]
pub struct Unlisted {
    kind: &'static str,
    text: String,
    /// Every window, as in `Listed`, when only the screens are not known. Python forgets by it what a
    /// closed window was.
    open: Option<Vec<Identity>>,
}

impl Unlisted {
    fn new(text: String, open: Option<Vec<Identity>>) -> Self {
        Self {
            kind: "operation",
            text,
            open,
        }
    }
}

/// Lists the windows by number, those of one workspace when the call names one.
pub fn list(asked: &Asked, socket: Option<&Path>) -> Result<Listed, Unlisted> {
    let mut windows = open(socket).map_err(|text| Unlisted::new(text, None))?;
    windows.sort_by_key(Window::place);
    let same = |w: &Window| (w.address.clone(), w.stable.clone(), w.class.clone(), w.pid);
    let open: Vec<_> = windows.iter().map(same).collect();
    let wanted = asked.workspace.as_deref().map(|named| match named {
        BACKGROUND => &*FACTS.background,
        number => number,
    });
    if let Some(wanted) = wanted {
        windows.retain(|window| window.workspace == wanted);
    }
    let monitors = match monitors(socket) {
        Ok(monitors) => monitors,
        Err(text) => return Err(Unlisted::new(text, Some(open))),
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
