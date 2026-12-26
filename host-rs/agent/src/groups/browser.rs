//! A browser that stays open for a conversation (`web/browserops.py`): pages that need one, and what the
//! user builds. It is driven in the reader of pages, one thing at a time. Here is what the model may have
//! it do, and what it is told of a page.
//!
//! All that a page shows is the words of others. A password that was typed is left out of whatever is
//! shown, kept or logged from then on.

use std::{
    any::Any,
    collections::{HashMap, HashSet, VecDeque},
    path::PathBuf,
    sync::{
        Arc, LazyLock, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use jarvis_gate::Args;
use jarvis_operations::pc;
use jarvis_outgoing::{
    text::{is_printable, is_space},
    url::split,
};
use jarvis_pictures::{PC_PIXELS, PICTURE, SHOWN_SIDE, prepare_within};
use jarvis_program::words::fill;
use jarvis_reader::{Lease, Question, Talk};
use jarvis_secrets::typed::{TYPED, typed};
use jarvis_services::Place;
use jarvis_tools_web::{
    address::{host, one_site},
    reading::is_verification,
    text::cut_inert,
};
use regex::Regex;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::time::{sleep, timeout};

use super::{
    links::{self, Links, WEB, data_url, kept, page_chars, reason, runtime, text, withheld},
    shown,
};
use crate::{
    observed::{self, Observed},
    tool::{Asked, Done, Facts, Failed, GATE, Group, How, ended, stopped},
};

const OPENS: &str = "browser_open";
const PREVIEWS: &str = "browser_preview";
const ACTS: &str = "browser_act";
const SHOWS: &str = "browser_screenshot";
const TOOLS: [&str; 4] = [OPENS, PREVIEWS, ACTS, SHOWS];
/// How long the reader may take beyond the time that it was told to have.
const LONGER: Duration = Duration::from_secs(15);
/// How long it may take to begin. No browser starts before it is told what to do.
const BEGINS: Duration = Duration::from_secs(30);
/// How long a click or typing may still take once the request ends: what it did is worth to know.
const LAST: Duration = Duration::from_secs(5);
/// How long after the browser closed by itself nothing of it is kept here.
const LATER: Duration = Duration::from_secs(5);
/// What the lines beside a page's text and its elements take at most.
const LINES: usize = 200;
const LEAST: usize = 200;
/// The argument that a bound call has where words stand for others.
const HIDES: &str = "hidden";
/// Those of Jarvis Web: which view of a preview was meant, what the browser is told, and whether a picture
/// is of a preview.
const VIEWED: &str = "generation";
const TOLD: &str = "commands";
const PRIVATE: &str = "private_preview";
/// The most of what a preview says of itself.
const MEASURED: usize = 1200;
/// How much of a build's name is said.
const BUILD: usize = 12;
/// In place of the address of a preview's server.
const SERVER: &str = "[preview]";

/// Words of `contracts/web.json`.
fn say(what: &str, with: &[(&str, &str)]) -> String {
    let words = WEB["said"]["browser"][what].as_str();
    fill(words.unwrap_or_default(), with)
}

fn does(what: &str, with: &[(&str, &str)]) -> String {
    let words = WEB["said"]["browser_does"][what].as_str();
    fill(words.unwrap_or_default(), with)
}

fn limit(name: &str) -> usize {
    let limit = WEB["browser"][name].as_u64().unwrap_or_default();
    usize::try_from(limit).unwrap_or_default()
}

fn is_one_of(name: &str, word: &str) -> bool {
    let words = WEB["browser"][name].as_array();
    words.is_some_and(|words| words.iter().any(|one| one == word))
}

/// What stands wherever a password that was typed would show.
fn hidden() -> &'static str {
    WEB["browser"]["hidden"].as_str().unwrap_or_default()
}

fn failed(why: String) -> Failed {
    Failed::new(How::Failed, why)
}

/// Something on a page that can be used, by its reference (`e3`), role and visible name.
#[derive(Clone, Deserialize)]
struct Element(String, String, String);

/// What a page shows.
#[derive(Deserialize)]
struct View {
    url: String,
    title: String,
    text: String,
    elements: Vec<Element>,
    /// It is too big to tell what it hides, so none of it is shown.
    withheld: bool,
}

/// Why the browser did not do what it was told.
enum Trouble {
    Failed(String),
    /// It was not begun, which is told as it is.
    Told(Failed),
    /// It may have done it.
    Uncertain(String),
}

impl Trouble {
    /// The same as it is told of a call, where `what` names the words for one that only failed.
    fn of(self, what: &str) -> Failed {
        match self {
            Self::Failed(why) => failed(say(what, &[("why", &why)])),
            Self::Told(failed) => failed,
            Self::Uncertain(why) => Failed::new(How::Uncertain, say("uncertain", &[("why", &why)])),
        }
    }
}

/// A browser, for as long as this is there.
struct Open {
    talk: Talk,
    lease: Lease,
}

#[derive(Default)]
struct State {
    web: Option<Open>,
    /// The preview that the model works in, and the scheme and host of its server.
    preview: Option<(Open, String)>,
    passwords: Passwords,
    /// What stands in a bound call where something is hidden, the newest last.
    bound: VecDeque<(u64, Args)>,
    /// Numbers what was bound, and each use of the web's browser.
    serial: u64,
    uses: u64,
    of_web: OfWeb,
}

/// What Jarvis Web keeps besides: a preview there may change with each step of the work.
#[derive(Default)]
struct OfWeb {
    /// What the preview shows, to open it again.
    shows: Option<Shows>,
    /// Which view of it was the last.
    generation: u64,
    /// The references as they are shown, new ones for each view, with those of the browser.
    references: HashMap<String, String>,
    shown: u64,
    /// The sites that a call named or that were asked about.
    allowed: HashSet<String>,
}

/// What a preview shows.
#[derive(Clone)]
struct Shows {
    /// The background command whose server it is. Without one, a folder is shown.
    task: String,
    /// A file or a folder, or a path of that server.
    path: String,
}

/// What the modes of a conversation share.
struct Shared {
    links: Arc<Links>,
    state: Mutex<State>,
    /// Whether there is a preview, for who cannot wait until the browser is free.
    in_preview: AtomicBool,
}

impl Shared {
    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn end_preview(&self, state: &mut State) {
        state.preview = None;
        state.of_web.shows = None;
        state.of_web.references.clear();
        self.in_preview.store(false, Ordering::Relaxed);
    }
}

pub struct Browsing {
    shared: Arc<Shared>,
    /// Seconds without use after which a browser closes.
    idle: f64,
    /// What a preview's server must know of the settings. None when they name no folder of the user's.
    files: Option<Value>,
    pictures: PathBuf,
}

impl Browsing {
    pub fn new(values: &Map<String, Value>, place: &Place, links: Arc<Links>) -> Self {
        let has_workspace = || Some(pc::boundary(values, place, true)?.workspace.is_some());
        let is_of_web = links.is_of_web();
        let files = || {
            Some(json!({
                "files": values["files"],
                "sandbox": place.sandbox,
                "home": place.home(),
                "protected": pc::protected(values, place)?,
                "workspace": has_workspace()?,
                // The folder of a web chat's files is all there is, so it may be a page itself.
                "whole": is_of_web,
                "root": runtime(place).join("preview"),
            }))
        };
        Self {
            shared: Arc::new(Shared {
                links,
                state: Mutex::default(),
                in_preview: AtomicBool::new(false),
            }),
            idle: values["browser"]["idle_close_s"]
                .as_f64()
                .unwrap_or_default(),
            files: files(),
            pictures: shown::folder(place),
        }
    }

    // --- the browser ----------------------------------------------------------------------------

    /// Has the reader keep a browser, and says where its preview begins.
    fn begun(&self, asked: &Asked<'_>, preview: Option<&Value>) -> Result<(Open, String), Trouble> {
        let question = Question::Browser {
            request: &asked.desk.request,
            idle: self.idle,
            preview,
        };
        let begins = async {
            let (mut talk, lease) = self.shared.links.reader().ask(&question).await?;
            let (said, _) = talk.whole(|_| Value::Null).await?;
            anyhow::Ok((Open { talk, lease }, said))
        };
        let tasks = asked.desk.toolbox.tasks();
        let begun = tasks.block_on(async {
            tokio::select! {
                begun = timeout(BEGINS, begins) => Some(begun),
                () = ended(&asked.desk.stop) => None,
            }
        });
        let begun = begun.ok_or_else(|| Trouble::Told(stopped()))?;
        let away = || Trouble::Failed(say("away", &[]));
        let (open, said) = begun.map_err(|_| away())?.map_err(|_| away())?;
        let said = found(said)?;
        let address = said["address"].as_str().unwrap_or_default();
        Ok((open, address.to_owned()))
    }

    /// Has the browser do one thing: that of the preview when there is one. One that `acts` may have done
    /// it even when nothing is heard of it any more.
    fn told(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
        mut what: Value,
        acts: bool,
    ) -> Result<(Value, Vec<u8>), Trouble> {
        if asked.desk.stop.is_set() {
            return Err(Trouble::Told(stopped()));
        }
        let left = asked.moment.until.saturating_duration_since(Instant::now());
        what["left"] = left.as_secs_f64().into();
        let open = match (&mut state.preview, &mut state.web) {
            (Some((open, _)), _) | (None, Some(open)) => open,
            (None, web) => web.insert(self.begun(asked, None)?.0),
        };
        let tasks = asked.desk.toolbox.tasks();
        let answer = tasks.block_on(async {
            let answer = async {
                open.talk.say_whole(&what, &[]).await?;
                open.talk.whole(|_| Value::Null).await
            };
            let ends = async {
                ended(&asked.desk.stop).await;
                if acts {
                    sleep(LAST).await;
                }
            };
            tokio::select! {
                answer = timeout(left + LONGER, answer) => Some(answer),
                () = ends => None,
            }
        });
        if matches!(answer, Some(Err(_))) {
            self.shared.links.reader().leave(&open.lease);
        }
        let is_stopped = answer.is_none();
        if let Some(Ok(Ok((said, data)))) = answer {
            self.rests(asked, state);
            return Ok((found(said)?, data));
        }
        // What it had open is gone with it.
        if state.preview.is_some() {
            self.shared.end_preview(state);
        } else {
            state.web = None;
        }
        let why = say("slow", &[]);
        Err(if acts {
            Trouble::Uncertain(say("lost", &[("why", &why)]))
        } else if is_stopped {
            Trouble::Told(stopped())
        } else {
            Trouble::Failed(why)
        })
    }

    /// Lets go of the reader once the web's browser has closed by itself. A preview's server goes on.
    fn rests(&self, asked: &Asked<'_>, state: &mut State) {
        if state.preview.is_some() {
            return;
        }
        state.uses += 1;
        let (shared, used) = (Arc::downgrade(&self.shared), state.uses);
        let idle = Duration::try_from_secs_f64(self.idle).unwrap_or_default() + LATER;
        asked.desk.toolbox.tasks().spawn(async move {
            sleep(idle).await;
            // Whoever holds it uses the browser.
            if let Some(shared) = shared.upgrade()
                && let Ok(mut state) = shared.state.try_lock()
                && state.uses == used
            {
                state.web = None;
            }
        });
    }

    /// What the open page showed last. None when nothing is open.
    fn view(&self, asked: &Asked<'_>, state: &mut State) -> Option<View> {
        if state.preview.is_none() && state.web.is_none() {
            return None;
        }
        let said = self.told(asked, state, json!({"do": "view"}), false);
        serde_json::from_value(said.ok()?.0["view"].take()).ok()
    }

    /// What the page shows after the browser did something.
    fn seen(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
        what: Value,
        acts: bool,
    ) -> Result<View, Trouble> {
        let mut said = self.told(asked, state, what, acts)?.0;
        serde_json::from_value(said["view"].take()).map_err(|_| Trouble::Failed(say("slow", &[])))
    }

    // --- reading --------------------------------------------------------------------------------

    /// Words what a page shows: its address, a part of its text and the elements it offers. `named` is the
    /// address that led there, if one did just now.
    fn page(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
        view: View,
        part: usize,
        named: &str,
    ) -> Result<Done, Failed> {
        self.may_show(state, &view, named)?;
        let names = view.elements.iter().map(|Element(_, _, name)| &**name);
        let texts: Vec<_> = std::iter::once(&*view.text).chain(names).collect();
        let is_preview = state.preview.is_some();
        self.shared.links.found(&view.url, &texts, is_preview);
        let hide = |text: &str| state.passwords.left_out(text);
        let (address, title) = (hide(&view.url), hide(&view.title));
        let elements = view
            .elements
            .into_iter()
            .map(|Element(at, role, name)| Element(at, role, hide(&name)));
        let mut elements: Vec<_> = elements.collect();
        let site = host(&view.url);
        let head = if is_preview && self.is_of_web() {
            state.of_web.view(&mut elements);
            let path = split(&address).map(|parts| parts.path).unwrap_or_default();
            match &state.of_web.shows {
                Some(Shows { task, .. }) if !task.is_empty() => {
                    format!("Private preview of {task}, {path}: {title}")
                }
                _ => format!("Private static preview {path}: {title}"),
            }
        } else if title.is_empty() {
            say("page", &[("address", &address)])
        } else {
            let with = [("title", &*title), ("host", &site), ("address", &address)];
            say("titled", &with)
        };
        let headroom = WEB["answers"]["headroom"].as_u64().unwrap_or_default();
        let headroom = usize::try_from(headroom).unwrap_or_default();
        let room = page_chars(asked.desk, headroom);
        let (listed, count) = listed(&elements, room / limit("element_share"));
        let taken = head.chars().count() + listed.chars().count() + LINES;
        let parts = parts(&hide(&view.text), room.saturating_sub(taken).max(LEAST));
        let number = part.min(parts.len());
        let (mut lines, mut notes) = (vec![head], Vec::new());
        if parts.len() > 1 {
            let (at, of) = (number.to_string(), parts.len().to_string());
            lines.push(say("part", &[("number", &at), ("count", &of)]));
            if number < parts.len() {
                notes.push(say("more", &[("number", &(number + 1).to_string())]));
            }
        }
        if view.withheld {
            lines.push(say("withheld", &[]));
            notes.push(say("too_big", &[]));
        } else {
            let part = &parts[number - 1];
            lines.push(if part.is_empty() {
                say("no_text", &[])
            } else {
                part.clone()
            });
        }
        if !elements.is_empty() {
            let (some, all) = (count.to_string(), elements.len().to_string());
            lines.push(if count < elements.len() {
                say("elements_some", &[("count", &some), ("total", &all)])
            } else {
                say("elements", &[])
            });
            lines.push(listed);
        }
        let text = self.without_server(state, lines.join("\n"));
        Ok(Done {
            origin: "web".into(),
            note: notes.join(" "),
            ..Done::of(cut_inert(&text, room))
        })
    }

    // --- in Jarvis Web --------------------------------------------------------------------------

    fn is_of_web(&self) -> bool {
        self.shared.links.is_of_web()
    }

    /// A text without the address of the preview's server, which says nothing and changes each time.
    fn without_server(&self, state: &State, text: String) -> String {
        match &state.preview {
            Some((_, server)) if self.is_of_web() && !server.is_empty() => {
                text.replace(server, SERVER)
            }
            _ => text,
        }
    }

    /// Refuses a page of the web that is a verification screen, or on a site that the server does not let
    /// this user reach. A page can move on by itself, so each one that is shown comes by here.
    fn may_show(&self, state: &mut State, view: &View, named: &str) -> Result<(), Failed> {
        if !self.is_of_web() || state.preview.is_some() {
            return Ok(());
        }
        if is_verification(&view.title, &view.text) {
            self.shared.links.challenged([named, &view.url]);
            let words = links::say("answers", "challenge", &[]);
            return Err(failed(words).said_by("web", ""));
        }
        self.may_reach(state, &view.url)
    }

    /// Asks before a page is reached or shown whose site no call named. When it may not be, the browser is
    /// closed, so that nothing of it is read.
    fn may_reach(&self, state: &mut State, address: &str) -> Result<(), Failed> {
        let site = one_site(address);
        if !self.is_of_web() || (!site.is_empty() && state.of_web.allowed.contains(&site)) {
            return Ok(());
        }
        let whys = self.shared.links.leaves(&[address.to_owned()]);
        match whys.into_iter().next() {
            Some(why) if why.is_empty() => {
                state.of_web.allowed.insert(site);
                Ok(())
            }
            why => {
                self.shared.end_preview(state);
                state.web = None;
                Err(Failed {
                    category: "blocked",
                    ..Failed::new(How::Refused, why.unwrap_or_default())
                })
            }
        }
    }

    /// The browser's own reference for one that the model wrote.
    fn native(&self, state: &State, written: &str) -> Result<String, Failed> {
        let at = reference(written)?;
        if !self.is_of_web() || state.preview.is_none() {
            return Ok(at);
        }
        let native = state.of_web.references.get(&at).cloned();
        native.ok_or_else(|| failed("This reference expired. Use the latest preview.".into()))
    }

    /// Opens a preview again that the browser closed because nobody used it. Nothing is done twice in it.
    fn reopened(&self, asked: &Asked<'_>, state: &mut State) -> Result<(), Failed> {
        if !self.is_of_web() || state.preview.is_none() {
            return Ok(());
        }
        let shows = state.of_web.shows.clone();
        if let Some(shows) = shows
            && self.view(asked, state).is_none()
            && !self.previewed(asked, state, shows, 1)?.is_ok
        {
            return Err(failed("The current preview could not be reopened.".into()));
        }
        Ok(())
    }

    /// What the open preview says of itself, and what tells this build of it from others.
    fn measured(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
    ) -> Result<(Map<String, Value>, String), Trouble> {
        let mut said = self.told(asked, state, json!({"do": "observe"}), false)?.0;
        let build = said["build"].as_str().unwrap_or_default().to_owned();
        let Value::Object(measured) = said["state"].take() else {
            return Err(Trouble::Failed(say("slow", &[])));
        };
        Ok((measured, build))
    }

    /// Adds to what a preview shows what was measured of it, and whether that is what `check` asks for.
    /// `before` is what was measured before something was done.
    fn observed(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
        page: Done,
        before: Option<&Map<String, Value>>,
        check: &str,
    ) -> Result<Done, Trouble> {
        let (after, build) = self.measured(asked, state)?;
        let has = |list: &str| {
            let list = after.get(list).and_then(Value::as_array);
            list.is_some_and(|list| !list.is_empty())
        };
        let is_whole = !build.is_empty() && observed::is_loaded(&after) && !has("failed");
        let shows = |before| check.is_empty() || observed::compare(before, &after, check);
        let is_ok = is_whole && before.is_none_or(shows);
        let measured = Value::from(after.clone()).to_string();
        let measured = state.passwords.left_out(&measured);
        let measured: String = measured.chars().take(MEASURED).collect();
        let measured = self.without_server(state, measured);
        let named: String = build.chars().take(BUILD).collect();
        let named = if named.is_empty() {
            "incomplete"
        } else {
            &named
        };
        let headroom = WEB["answers"]["headroom"].as_u64().unwrap_or_default();
        let room = page_chars(asked.desk, usize::try_from(headroom).unwrap_or_default());
        let text = format!("Output manifest {named}. {measured}\n{}", page.text);
        let note = if !is_whole {
            "A preview asset or response was missing. Check the build and reopen it.".into()
        } else if check.is_empty() {
            page.note.clone()
        } else {
            let outcome = if is_ok { "passed" } else { "failed" };
            format!("Measured {check}: {outcome}. {}", page.note)
        };
        let size = |name: &str| after.get(name).and_then(Value::as_u64).unwrap_or_default();
        Ok(Done {
            text: cut_inert(&text, room).to_owned(),
            note,
            is_ok,
            has_acted: before.is_some(),
            observed: Some(Box::new(Observed {
                build,
                check: check.into(),
                has_errors: !after.contains_key("errors") || has("errors"),
                initial: before.map(observed::initial_state).unwrap_or_default(),
                viewport: (size("width"), size("height")),
            })),
            ..page
        })
    }

    /// Only what the user builds is clicked in a web chat.
    fn may_act(&self, state: &State) -> Result<(), Failed> {
        if self.is_of_web() && state.preview.is_none() {
            let why =
                "browser_act is only allowed on a local browser_preview page, not public websites";
            return Err(Failed::new(How::Refused, why));
        }
        Ok(())
    }

    /// Binds an action in a preview to the view that it was meant for. None: it is a click or typing.
    fn bind_action(&self, asked: &Asked<'_>, state: &mut State) -> Result<Option<Args>, Failed> {
        let action = asked.args.get("action").and_then(Value::as_str);
        if action == Some("observe") {
            self.reopened(asked, state)?;
        }
        let commands = observed::commands(asked.args).ok_or_else(|| {
            failed("Give one preview action and only its required arguments.".into())
        })?;
        let view = self.view(asked, state);
        let view = view.ok_or_else(|| failed("Open a fresh preview.".into()))?;
        if action.unwrap_or("element") == "element" {
            return Ok(None);
        }
        let mut bound = asked.args.clone();
        bound.insert(VIEWED.into(), state.of_web.generation.into());
        bound.insert(TOLD.into(), json!(commands));
        bound.insert("page".into(), view.url.into());
        Ok(Some(bound))
    }

    fn open(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let of = |name: &str| text(asked.args, name).trim_matches(is_space);
        let (url, link, part) = (of("url"), of("link"), part(asked.args));
        if !url.is_empty() && !link.is_empty() {
            return Err(failed(say("both", &[])));
        }
        let opens = |url: &str| json!({"do": "open", "url": url});
        let mut state = self.shared.state();
        if url.is_empty() && link.is_empty() {
            let view = self.view(asked, &mut state);
            let view = view.ok_or_else(|| failed(say("nothing_on", &[])))?;
            return self.page(asked, &mut state, view, part, "");
        }
        let address = if link.is_empty() {
            // The preview's own server is in nobody's search, and its browser reaches nothing else.
            let own = state.preview.as_ref().map(|(_, own)| own);
            if own.is_some_and(|own| origin(url).as_ref() == Some(own)) {
                url.to_owned()
            } else {
                let address = self.shared.links.address(asked, json!({"admit": url}))?;
                self.shared.end_preview(&mut state);
                state.of_web.allowed.insert(one_site(&address)); // the call named it
                address
            }
        } else {
            let what = json!({"do": "link", "ref": self.native(&state, link)?});
            let said = self.told(asked, &mut state, what, false);
            let said = said.map_err(|trouble| trouble.of("unopened"))?.0;
            let address = said["address"].as_str().unwrap_or_default().to_owned();
            let is_preview = state.preview.is_some();
            self.shared.links.found(&address, &[], is_preview);
            if self.is_of_web() && !is_preview {
                let address = self
                    .shared
                    .links
                    .address(asked, json!({"admit": address}))?;
                self.may_reach(&mut state, &address)?;
                address
            } else {
                address
            }
        };
        let view = self.seen(asked, &mut state, opens(&address), false);
        let view = view.map_err(|trouble| trouble.of("unopened"))?;
        self.page(asked, &mut state, view, part, &address)
    }

    fn preview(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let mut state = self.shared.state();
        let shows = Shows {
            task: text(asked.args, "task").into(),
            path: text(asked.args, "path").into(),
        };
        if shows.task.is_empty() && shows.path.is_empty() {
            return Err(failed(
                "Give the path of a page, or the task that serves one.".into(),
            ));
        }
        self.previewed(asked, &mut state, shows, part(asked.args))
    }

    fn previewed(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
        shows: Shows,
        part: usize,
    ) -> Result<Done, Failed> {
        self.shared.end_preview(state);
        let mut files = self.files.clone();
        let files = files.as_mut().ok_or_else(|| failed(say("away", &[])))?;
        files["path"] = shows.path.as_str().into();
        files["task"] = shows.task.as_str().into();
        let begun = self.begun(asked, Some(files));
        let (open, address) = begun.map_err(|trouble| trouble.of("unpreviewed"))?;
        let origin = origin(&address).unwrap_or_default();
        state.preview = Some((open, origin));
        self.shared.in_preview.store(true, Ordering::Relaxed);
        state.of_web.shows = Some(shows);
        let opens = json!({"do": "open", "url": address});
        let page = match self.seen(asked, state, opens, false) {
            Ok(view) => {
                let page = self.page(asked, state, view, part, "")?;
                if self.is_of_web() {
                    self.observed(asked, state, page, None, "")
                } else {
                    Ok(page)
                }
            }
            Err(trouble) => Err(trouble),
        };
        if !page.as_ref().is_ok_and(|page| page.is_ok) {
            self.shared.end_preview(state);
        }
        page.map_err(|trouble| trouble.of("unpreviewed"))
    }

    fn show(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let mut state = self.shared.state();
        self.reopened(asked, &mut state)?;
        let view = self.view(asked, &mut state);
        let view = view.ok_or_else(|| failed(say("nothing_open", &[])))?;
        self.may_show(&mut state, &view, "")?;
        let part = part(asked.args);
        let shoots = json!({"do": "screenshot", "part": part});
        let shot = self.told(asked, &mut state, shoots, false);
        let (said, data) = shot.map_err(|trouble| trouble.of("untaken"))?;
        let title = said["title"].as_str().unwrap_or_default();
        let title = state.passwords.left_out(title);
        let urls = said["urls"].as_array();
        let is_private = self.is_of_web() && state.preview.is_some();
        for url in urls.into_iter().flatten().filter_map(Value::as_str) {
            if !is_private {
                self.may_reach(&mut state, url)?;
            }
        }
        let last = urls.and_then(|urls| urls.last()?.as_str());
        let site = host(last.unwrap_or_default());
        let title = if title.is_empty() { &site } else { &title };
        let number = part.to_string();
        // The model checks what it built. A page's title is the page's words, and this name is read
        // beside them.
        let name = say("look", &[("number", &number)]);
        let made = |name: &str, side| {
            prepare_within(&data, PC_PIXELS, side).map_err(|wrong| {
                let why = wrong.words_of(name, PC_PIXELS);
                failed(say("unshown", &[("why", &why)]))
            })
        };
        let look = || {
            let look = made(&name, const { PICTURE.at("side").whole() as u32 })?;
            Ok((name.clone(), data_url(look.mime, &look.bytes)))
        };
        if is_private {
            // Nothing of the work is kept among the pictures of the chat.
            return Ok(Done {
                origin: "web".into(),
                looks: vec![look()?],
                ..Done::of(format!("Private preview capture {part}."))
            });
        }
        let picture = made(title, SHOWN_SIDE)?;
        let path = shown::keep(&self.pictures, &picture)
            .map_err(|error| failed(say("unkept", &[("why", &reason(&error))])))?;
        let caption = say("caption", &[("title", title), ("host", &site)]);
        Ok(Done {
            origin: "web".into(),
            note: say("shown", &[]),
            picture: Some((path.display().to_string(), caption)),
            looks: vec![look()?],
            ..Done::of(say("screen", &[("number", &number), ("host", &site)]))
        })
    }

    // --- acting ---------------------------------------------------------------------------------

    /// Binds a click or typing to the element that the page shows now. It is done only if that is still
    /// there then.
    fn bind(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        let mut state = self.shared.state();
        self.may_act(&state)?;
        if self.is_of_web()
            && let Some(bound) = self.bind_action(asked, &mut state)?
        {
            return Ok(bound);
        }
        let at = self.native(&state, text(asked.args, "element"))?;
        let view = self.view(asked, &mut state);
        let gone = || failed(say("no_element", &[]));
        let view = view.ok_or_else(gone)?;
        let element = view.elements.iter().find(|element| element.0 == at);
        let Element(_, role, name) = element.cloned().ok_or_else(gone)?;
        let most = limit("said_address");
        if host(&view.url).chars().count() > most {
            return Err(failed(say("long_host", &[])));
        }
        let words = text(asked.args, "text").trim_matches(is_space);
        if [TYPED, hidden()].iter().any(|one| words.contains(one)) {
            return Err(failed(say("placeholder", &[])));
        }
        if !words.is_empty() && !is_one_of("typable", &role) {
            // The element's name is the page's words, and these are Jarvis's.
            return Err(failed(say("no_typing", &[("ref", &at)])));
        }
        let is_password =
            !words.is_empty() && self.takes_password(asked, &mut state, &at, words)?;
        if !words.is_empty() {
            let holds_one = state.passwords.left_out(words) != words;
            typed(ACTS, asked.args, is_password || holds_one);
        }
        let mut bound = asked.args.clone();
        if self.is_of_web() {
            bound.insert(VIEWED.into(), state.of_web.generation.into());
        }
        for (name, value) in [("element", &at), ("role", &role), ("name", &name)] {
            bound.insert(name.into(), value.as_str().into());
        }
        let page = GATE["tools"]["asked"].as_str().unwrap_or_default();
        bound.insert(page.into(), view.url.into());
        if role == "link" && words.is_empty() {
            let what = json!({"do": "href", "ref": at});
            let said = self.told(asked, &mut state, what, false);
            let mut said = said.map_err(|trouble| trouble.of("unread_link"))?.0;
            let to = said["address"].take();
            if host(to.as_str().unwrap_or_default()).chars().count() > most {
                return Err(failed(say("long_link", &[])));
            }
            bound.insert("goes_to".into(), to);
        }
        Ok(state.shown_bound(bound, is_password))
    }

    /// Whether a field takes a password. One that may be typed there is hidden from now on.
    fn takes_password(
        &self,
        asked: &Asked<'_>,
        state: &mut State,
        at: &str,
        words: &str,
    ) -> Result<bool, Failed> {
        let what = json!({"do": "input_type", "ref": at});
        let said = self.told(asked, state, what, false);
        let said = said.map_err(|trouble| trouble.of("unread_field"))?.0;
        let kind = said["type"].as_str().unwrap_or_default();
        if is_one_of("untypable", kind) {
            return Err(Failed::new(How::Refused, say("no_field", &[])));
        }
        if WEB["browser"]["unseen"] != kind {
            return Ok(false);
        }
        typed(ACTS, asked.args, true);
        if state.preview.is_none() && !self.shared.links.says(asked, words) {
            return Err(Failed::new(How::Refused, say("not_the_owners", &[])));
        }
        state.passwords.typed(words);
        Ok(true)
    }

    fn act(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let mut state = self.shared.state();
        self.may_act(&state)?;
        let meant = asked.args.get(VIEWED).and_then(Value::as_u64);
        if self.is_of_web() && meant != Some(state.of_web.generation) {
            return Err(failed("The preview changed. Use the latest view.".into()));
        }
        let mut args = asked.args.clone();
        let mut is_password = false;
        if let Some(number) = args.get(HIDES).and_then(Value::as_u64) {
            let at = state.bound.iter().position(|(one, _)| *one == number);
            let real = at.and_then(|at| state.bound.remove(at));
            let (_, real) = real.ok_or_else(|| failed(say("closed", &[])))?;
            is_password = text(&args, "text") == hidden() && real.contains_key("text");
            args.extend(real);
        }
        let of = |name: &str| text(&args, name);
        let page = of(GATE["tools"]["asked"].as_str().unwrap_or_default());
        let expect = [of("element"), of("role"), of("name")];
        let words = of("text").trim_matches(is_space);
        let commands = args.get(TOLD).filter(|_| self.is_of_web());
        let acts = commands.is_none_or(|commands| *commands != json!([]));
        let what = if let Some(commands) = commands {
            json!({"do": "act", "commands": commands, "page": page})
        } else if words.is_empty() {
            json!({
                "do": "click",
                "expect": expect,
                "page": page,
                "goes_to": args.get("goes_to"),
            })
        } else {
            json!({
                "do": "fill",
                "expect": expect,
                "page": page,
                "text": words,
                "submit": submits(&args),
                "password": is_password,
            })
        };
        let before = if self.is_of_web() {
            let before = self.measured(asked, &mut state);
            Some(before.map_err(|trouble| trouble.of("undone"))?.0)
        } else {
            None
        };
        let view = self.seen(asked, &mut state, what, acts);
        let view = view.map_err(|trouble| trouble.of("undone"))?;
        let page = self.page(asked, &mut state, view, 1, "")?;
        let Some(before) = before else {
            return Ok(page);
        };
        let check = text(asked.args, "expect");
        let observed = self.observed(asked, &mut state, page, Some(&before), check);
        observed.map_err(|_| {
            self.shared.end_preview(&mut state);
            let why = "The input was sent but the result could not be checked.";
            Failed::new(How::Uncertain, why)
        })
    }
}

impl OfWeb {
    /// Begins another view, whose elements get references that none had before.
    fn view(&mut self, elements: &mut [Element]) {
        self.generation += 1;
        self.references.clear();
        for Element(at, _, _) in elements {
            self.shown += 1;
            let shown = format!("e{}", self.shown);
            self.references
                .insert(shown.clone(), std::mem::replace(at, shown));
        }
    }
}

impl State {
    /// A bound call as it may be kept and shown. `act` finds again what is hidden in it.
    fn shown_bound(&mut self, mut bound: Args, is_password: bool) -> Args {
        let mut real = Args::new();
        for (name, value) in &mut bound {
            let Some(words) = value.as_str() else {
                continue;
            };
            let shown = if is_password && name == "text" {
                hidden().to_owned()
            } else {
                self.passwords.left_out(words)
            };
            if shown != words {
                real.insert(name.clone(), std::mem::replace(value, shown.into()));
            }
        }
        if !real.is_empty() {
            self.serial += 1;
            bound.insert(HIDES.into(), self.serial.into());
            self.bound.push_back((self.serial, real));
            if self.bound.len() > limit("bound") {
                self.bound.pop_front();
            }
        }
        bound
    }
}

/// What the browser said, or why it did not do it.
fn found(said: Value) -> Result<Value, Trouble> {
    let Some(why) = said["failed"].as_str() else {
        return Ok(said);
    };
    let kind = said["kind"].as_str();
    if let Some(origin) = said["origin"].as_str() {
        let how = match kind {
            Some("refused") => How::Refused,
            _ => How::Failed,
        };
        let note = said["note"].as_str().unwrap_or_default();
        return Err(Trouble::Told(Failed::new(how, why).said_by(origin, note)));
    }
    Err(match kind {
        Some("uncertain") => Trouble::Uncertain(why.into()),
        _ => Trouble::Failed(why.into()),
    })
}

/// The scheme and host of an address, with its port.
fn origin(address: &str) -> Option<String> {
    let parts = split(address.trim_matches(is_space))?;
    let (scheme, site) = (parts.scheme?, parts.netloc.filter(|site| !site.is_empty())?);
    Some(format!("{scheme}://{site}").to_lowercase())
}

/// A reference as the browser writes it (`e12`), whatever the model put around it.
fn reference(written: &str) -> Result<String, Failed> {
    let written = written
        .trim_matches(is_space)
        .trim_start_matches(['@', '[']);
    let at = written.trim_end_matches(']').to_lowercase();
    let number = at.strip_prefix('e').unwrap_or_default();
    if number.is_empty() || !number.bytes().all(|digit| digit.is_ascii_digit()) {
        return Err(failed(say("no_ref", &[])));
    }
    Ok(at)
}

fn part(args: &Args) -> usize {
    let part = args.get("part").and_then(Value::as_u64).unwrap_or(1);
    usize::try_from(part).unwrap_or(usize::MAX)
}

fn submits(args: &Args) -> bool {
    args.get("submit") != Some(&false.into())
}

/// Cuts a text into parts that each fit, at the ends of lines where possible.
fn parts(text: &str, room: usize) -> Vec<String> {
    let mut parts = Vec::new();
    let mut rest = text.trim_matches(is_space);
    while !rest.is_empty() && parts.len() < limit("parts") {
        let mut piece = cut_inert(rest, room);
        if piece.len() < rest.len()
            && let Some(end) = piece.rfind('\n')
            && piece[..end].chars().count() > room / 2
        {
            piece = &piece[..end];
        }
        parts.push(piece.to_owned());
        rest = rest[piece.len()..].trim_start_matches(is_space);
    }
    if parts.is_empty() {
        parts.push(String::new());
    }
    parts
}

/// The lines that name the elements that fit, and how many: fields first, then other controls, then
/// links.
fn listed(elements: &[Element], room: usize) -> (String, usize) {
    let mut sorted: Vec<_> = elements.iter().collect();
    sorted.sort_by_key(|Element(_, role, _)| match &**role {
        role if is_one_of("typable", role) => 0,
        "link" => 2,
        _ => 1,
    });
    let (mut lines, mut used) = (Vec::new(), 0);
    for Element(at, role, name) in sorted {
        let mut line = format!("[{at}] {role}");
        if !name.is_empty() {
            line += &format!(" \"{name}\"");
        }
        let marks = line.matches(['<', '>']).count();
        used += line.chars().count() + 1 + 3 * marks;
        if used > room {
            break;
        }
        lines.push(line);
    }
    (lines.join("\n"), lines.len())
}

// --- passwords ------------------------------------------------------------------------------------

/// The passwords that were typed, each with what finds it in every way that a page or an address may
/// write it.
#[derive(Default)]
struct Passwords(Vec<(String, Regex)>);

impl Passwords {
    fn typed(&mut self, password: &str) {
        if self.0.iter().any(|(one, _)| one == password) {
            return;
        }
        let ways: String = password
            .chars()
            .map(|letter| format!("(?:{})", ways(letter).join("|")))
            .collect();
        let written = Regex::new(&format!("(?i){ways}")).expect("each letter is spelled out");
        self.0.push((password.into(), written));
        // Within a longer one a shorter is not looked for.
        self.0
            .sort_by_key(|(one, _)| std::cmp::Reverse(one.chars().count()));
    }

    /// A text without them.
    fn left_out(&self, text: &str) -> String {
        let (mut kept, mut from) = (String::new(), 0);
        while let Some((start, end)) = self.next(text, from) {
            kept += &text[from..start];
            kept += hidden();
            from = end;
        }
        kept + &text[from..]
    }

    fn next(&self, text: &str, from: usize) -> Option<(usize, usize)> {
        let found = self.0.iter().filter_map(|(password, written)| {
            let is_short = password.chars().count() < limit("short_password");
            let mut from = from;
            loop {
                let found = written.find_at(text, from)?;
                // A short one is only one where it stands alone.
                if !is_short || stands_alone(text, found.start(), found.end()) {
                    return Some((found.start(), found.end()));
                }
                from = found.start() + text[found.start()..].chars().next()?.len_utf8();
            }
        });
        found.min_by_key(|(start, _)| *start)
    }
}

fn stands_alone(text: &str, start: usize, end: usize) -> bool {
    let around = [
        text[..start].chars().next_back(),
        text[end..].chars().next(),
    ];
    let is_word = |letter: char| letter.is_alphanumeric() || letter == '_';
    !around.into_iter().flatten().any(is_word)
}

/// Each way to write a letter: as itself, in percent signs (also twice over), and as HTML or JSON
/// spells it.
fn ways(letter: char) -> Vec<String> {
    let mut ways = vec![regex::escape(&letter.to_string())];
    let bytes = letter.encode_utf8(&mut [0; 4]).as_bytes().to_vec();
    let percent = |byte: &u8| format!("%(?:25)*{byte:02x}");
    ways.push(bytes.iter().map(percent).collect());
    let code = u32::from(letter);
    ways.push(format!("&#0*{code};"));
    ways.push(format!("&#x0*{code:x};"));
    let named = match letter {
        '&' => "&amp;",
        '<' => "&lt;",
        '>' => "&gt;",
        '"' => "&quot;",
        ' ' => r"\+",
        '/' => r"\\/",
        _ => "",
    };
    if !named.is_empty() {
        ways.push(named.into());
    }
    let short = match letter {
        '"' => r#"\\""#,
        '\\' => r"\\\\",
        '\n' => r"\\n",
        '\r' => r"\\r",
        '\t' => r"\\t",
        '\u{8}' => r"\\b",
        '\u{c}' => r"\\f",
        _ => "",
    };
    if !short.is_empty() {
        ways.push(short.into());
    }
    let units = letter.encode_utf16(&mut [0; 2]).to_vec();
    let unit = |unit: &u16| format!(r"\\u{unit:04x}");
    ways.push(units.iter().map(unit).collect());
    ways
}

// --- what a call does, in words -------------------------------------------------------------------

/// A bound element and its site.
fn place(args: &Args) -> String {
    static QUOTES: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r#"["'\u{201e}\u{201a}\u{ff02}\u{ff07}\u{ff1f}?\p{Pi}\p{Pf}]"#)
            .expect("the pattern is a pattern")
    });
    let name = text(args, "name").replace(|letter| !is_printable(letter), " ");
    let name = one_line(&QUOTES.replace_all(&name, " "), limit("said_name"));
    let name = if name.is_empty() {
        name
    } else {
        format!(" \"{name}\"")
    };
    let site = host(text(args, "page"));
    let site = if site.is_empty() {
        does("the_page", &[])
    } else {
        site
    };
    let role = args.get("role").and_then(Value::as_str);
    let role = role.unwrap_or("element");
    does("where", &[("role", role), ("name", &name), ("host", &site)])
}

fn one_line(text: &str, most: usize) -> String {
    let words = text.split(is_space).filter(|word| !word.is_empty());
    let line = words.collect::<Vec<_>>().join(" ");
    line.chars().take(most).collect()
}

/// Where a bound link goes: its name alone can say anything.
fn leads(args: &Args) -> String {
    let Some(to) = args.get("goes_to").and_then(Value::as_str) else {
        return String::new();
    };
    let site = host(to);
    let is_web = |scheme: &str| matches!(scheme, "http" | "https");
    let parts = split(to).filter(|parts| parts.scheme.as_deref().is_some_and(is_web));
    let Some(parts) = parts.filter(|_| !site.is_empty()) else {
        return does("goes_nowhere", &[]);
    };
    let mut path = if parts.path == "/" {
        String::new()
    } else {
        parts.path
    };
    if let Some(query) = parts.query.filter(|query| !query.is_empty()) {
        path += &format!("?{query}");
    }
    let room = limit("said_address").saturating_sub(site.chars().count());
    let to = format!("{site}{}", one_line(&path, room));
    does("goes", &[("to", &to)])
}

fn act_summary(args: &Args) -> String {
    let action = args.get("action").and_then(Value::as_str);
    if let Some(action) = action.filter(|action| *action != "element") {
        return format!("preview {action}");
    }
    let words = text(args, "text");
    let asked = GATE["tools"]["asked"].as_str().unwrap_or_default();
    if !words.is_empty() && !args.contains_key(asked) {
        return does("types", &[]); // nobody knows yet whether it is a password
    }
    let words = one_line(words, usize::MAX);
    if words.is_empty() {
        return does("clicks", &[("where", &place(args)), ("goes", &leads(args))]);
    }
    let types = does("writes", &[("words", &words), ("where", &place(args))]);
    if submits(args) {
        types + &does("enters", &[])
    } else {
        types
    }
}

impl Group for Browsing {
    fn has(&self, tool: &str) -> bool {
        TOOLS.contains(&tool)
    }

    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let is_preview = self.shared.in_preview.load(Ordering::Relaxed);
        Ok(Facts {
            // What a preview shows is the user's own, and it reaches nobody.
            is_unsteered: asked.tool.name == ACTS && is_preview,
            withheld: withheld(&asked.tool.name, asked.args),
            ..Facts::default()
        })
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        if asked.tool.name == ACTS {
            return self.bind(asked);
        }
        let mut args = asked.args.clone();
        if asked.tool.name == SHOWS && self.is_of_web() {
            let is_preview = self.shared.in_preview.load(Ordering::Relaxed);
            args.insert(PRIVATE.into(), is_preview.into());
        }
        Ok(args)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            PREVIEWS => self.preview(asked),
            ACTS => self.act(asked),
            SHOWS => self.show(asked),
            _ => self.open(asked),
        }
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        if asked.tool.name == ACTS {
            act_summary(asked.args)
        } else {
            asked.tool.summary(asked.args).unwrap_or_default()
        }
    }

    fn kept(&self, text: &str) -> String {
        kept(text)
    }

    fn withheld(&self, tool: &str, args: &Args) -> Vec<String> {
        withheld(tool, args)
    }

    /// An address stays as it was read. Reading on follows whatever page is open.
    fn stays(&self, tool: &str, args: &Args) -> bool {
        tool == OPENS && !text(args, "url").is_empty()
    }

    fn memory(&self) -> Option<Arc<dyn Any + Send + Sync>> {
        Some(self.shared.clone())
    }

    fn go_on(&mut self, memory: Arc<dyn Any + Send + Sync>) {
        if let Ok(shared) = memory.downcast::<Shared>() {
            // The other mode may not serve that folder.
            shared.end_preview(&mut shared.state());
            self.shared = shared;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_password_is_left_out_however_it_is_written() {
        let mut passwords = Passwords::default();
        assert_eq!(passwords.left_out("a & b"), "a & b");
        for password in ["pä/ss \"&\"", "ab", "p\u{e4}/ss"] {
            passwords.typed(password);
        }
        for text in [
            "pä/ss \"&\"",
            "PÄ/SS \"&\"",
            "p%C3%A4%2Fss%20%22%26%22",
            "p%25c3%25a4/ss+%2522&amp;%22",
            "p&#228;/ss &quot;&amp;&#34;",
            r#"p\u00e4\/ss \"&\""#,
        ] {
            let around = format!("x{text}y");
            assert_eq!(passwords.left_out(&around), "x[password]y", "{text}");
        }
        // The longest that a call can hold, of letters with the most ways to write them.
        passwords.typed(&"\u{1f511}".repeat(200));
        // Of two that begin alike the longer one is meant. A short one stands alone.
        assert_eq!(passwords.left_out("pä/ss"), "[password]");
        assert_eq!(
            passwords.left_out("ab, cab ab_ (AB)"),
            "[password], cab ab_ ([password])"
        );
    }

    #[test]
    fn a_long_page_is_cut_at_the_ends_of_lines() {
        let text = "one two\nthree <b>\nfour";
        assert_eq!(parts(text, 100), [text]);
        assert_eq!(parts(text, 12), ["one two", "three <b", ">\nfour"]);
        assert_eq!(parts("  ", 12), [""]);
        let long = "word\n".repeat(200);
        assert_eq!(parts(&long, 10).len(), limit("parts"));
    }

    #[test]
    fn only_so_many_elements_are_named_and_fields_come_first() {
        let element =
            |at: &str, role: &str, name: &str| Element(at.into(), role.into(), name.into());
        let elements = [
            element("e1", "link", "Home"),
            element("e2", "button", ""),
            element("e3", "textbox", "<i>"),
        ];
        let all = "[e3] textbox \"<i>\"\n[e2] button\n[e1] link \"Home\"";
        assert_eq!(listed(&elements, 100), (all.into(), 3));
        assert_eq!(listed(&elements, 25), ("[e3] textbox \"<i>\"".into(), 1));
        assert_eq!(listed(&elements, 24), (String::new(), 0));
    }

    #[test]
    fn a_reference_is_read_however_it_is_put() {
        for written in ["e12", " @E12", "[e12]", "@[e12]]"] {
            assert_eq!(reference(written).ok().as_deref(), Some("e12"));
        }
        for written in ["", "e", "12", "e1x", "button"] {
            assert!(reference(written).is_err(), "{written}");
        }
    }

    #[test]
    fn what_a_click_does_is_said_by_where_it_leads() {
        let of = |args: Value| act_summary(args.as_object().unwrap());
        let link = json!({
            "element": "e1", "role": "link", "name": "Buy “now”? \"x\"\u{200b}",
            "page": "https://a.example/", "goes_to": format!("https://b.example/{}", "c".repeat(99)),
        });
        let to = format!("b.example/{}", "c".repeat(70));
        assert_eq!(
            of(link),
            format!("click the link \"Buy now x\" on a.example, which goes to {to}")
        );
        let nowhere = json!({"role": "link", "page": "x", "goes_to": "javascript:alert(1)"});
        assert_eq!(
            of(nowhere),
            "click the link on the page, which goes to no web address"
        );
        let words = json!({"role": "textbox", "page": "", "text": " a  b ", "submit": false});
        assert_eq!(of(words), "type \"a b\" into the textbox on the page");
        assert_eq!(
            of(json!({"element": "e1", "text": "a"})),
            "type into the page"
        );
        // Nothing is clicked by what the user's own page is tried with.
        let wheel = json!({"action": "wheel", "dy": 400, "page": "http://127.0.0.1:4/"});
        assert_eq!(of(wheel), "preview wheel");
    }
}
