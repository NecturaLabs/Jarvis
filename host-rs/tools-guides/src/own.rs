//! The user's own guides: files in one folder of Jarvis's settings, theirs alone.

use std::path::Path;

use rustix::{
    fs::{CWD, fstat},
    io::Errno,
};

use crate::{
    Guide, Kind,
    facts::{FACTS, say},
    front,
    opened::{self, Unread, is_yours_alone},
    shipped,
    text::{is_name, length, tools},
};

/// The guides in `folder`, and why any file was left out. Without the folder there are none.
pub fn read(folder: &Path) -> (Vec<Guide>, Vec<String>) {
    let because = |what| {
        let folder = folder.to_string_lossy();
        (Vec::new(), vec![say("own", what, &[("folder", &folder)])])
    };
    let open = match opened::open_folder(CWD, folder) {
        Ok(open) => open,
        Err(Errno::NOENT) => return (Vec::new(), Vec::new()),
        Err(_) => return because("folder"),
    };
    if !fstat(&open).is_ok_and(|found| is_yours_alone(&found)) {
        return because("folder_shared");
    }
    let limits = &FACTS.limits.own;
    let limited = |what, limit: usize| say("own", what, &[("limit", &limit.to_string())]);
    let mut guides: Vec<Guide> = Vec::new();
    let mut left_out = Vec::new();
    let mut room = limits.descriptions;
    for (name, _) in opened::names(&open) {
        let shown = name.shown();
        let file = name.text();
        let name = match file.as_deref().map(|file| (file, file.strip_suffix(".md"))) {
            Some((_, Some(name))) => name,
            Some((_, None)) => continue,
            None if name.ends_with(".md") => "",
            None => continue,
        };
        let read = || {
            if !is_name(name) {
                return Err(say("own", "name", &[]));
            }
            if is_taken(name) {
                return Err(say("own", "taken", &[]));
            }
            if guides.len() >= limits.count {
                return Err(limited("count", limits.count));
            }
            let shared = say("own", "shared", &[]);
            let text = opened::read(&open, &format!("{name}.md"), limits.bytes, &shared);
            let text = text.map_err(|why| match why {
                Unread::Missing => say("file", "unreadable", &[]),
                Unread::Because(why) => why,
            })?;
            let read = front::plain(&text).ok_or_else(|| say("own", "front", &[]))?;
            let size = length(&read.0);
            if size > limits.description {
                return Err(limited("description", limits.description));
            }
            if size > room {
                return Err(limited("descriptions", limits.descriptions));
            }
            Ok(read)
        };
        match read() {
            Err(why) => left_out.push(format!("{shown}: {why}")),
            Ok((description, needs, body)) => {
                room -= length(&description);
                guides.push(Guide {
                    name: name.to_owned(),
                    description,
                    body,
                    kind: Kind::Own,
                    requires: tools(&needs),
                });
            }
        }
    }
    (guides, left_out)
}

/// Whether one of Jarvis's guides keeps its name.
fn is_taken(name: &str) -> bool {
    let may_be_replaced = FACTS.shipped.may_be_replaced.iter().any(|one| one == name);
    !may_be_replaced && shipped::names().any(|shipped| shipped == name)
}
